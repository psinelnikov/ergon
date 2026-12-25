# Shared task state for teams (design)

Status: built (T-016 to T-021). Written as a proposal in T-015; where the build departed from it, the text says so. [Shared task state for teams](teams.md) is the user-facing summary.

## The problem

Task state is local on purpose. `<state>/items`, `<state>/epics` and `<state>/runs` are gitignored, and the commits that cite task IDs are the lasting record (SKILL.md, "Task state is local"). That works for one person and their agents on one machine. A team doesn't get one queue: each person has their own `T-001`, nobody sees what the others approved, and two dispatchers can run the same work.

This note designs an **opt-in** shared mode. A project that doesn't turn it on behaves exactly as today. It covers:

1. where shared state lives and how it moves between machines,
2. allocating IDs without collisions (`next_id` in `ergon/tasks.py`; it takes `max + 1` over local files only),
3. concurrent, conflicting edits to the same task,
4. how one person's approval stamp is trusted on another person's machine,
5. an optional two-person rule for opus or security-sensitive tasks.

### What has to stay true

- **Humans approve, agents execute.** Sharing must not give an agent a new way to make a task look approved. Ideally it makes that harder than it is today.
- **No code is pushed by ergon.** Epic and task merges stay local. Shared mode pushes one thing: the state ref.
- **Standard library and git only.** No server, no database, no Python dependencies.
- **Offline still works** for reading, proposing and working tasks. Approving and dispatching in shared mode need the network, because they need to know what everyone else has done.
- **Task files keep their format**, so every existing command keeps working on them.

## Where shared state lives: the options

| | A. Orphan `ergon-state` branch | B. Shared directory | C. Commit task files to the trunk | D. Forge issues (GitHub) as the store |
|---|---|---|---|---|
| Transport | git fetch/push of one ref | NFS, a synced folder, or one shared host | normal code pushes | `gh` API calls |
| History and audit | full git history of every change | none | full, but mixed into code history | the forge's |
| Concurrency | push is compare-and-swap on the ref; ergon merges | `flock` over network filesystems is unreliable; sync tools make "conflicted copy" files | merge conflicts in code PRs; epic and task branches carry stale copies of the queue | the API's, per issue |
| Offline | yes, sync later | no | yes | no |
| Trust of approvals | signed commits can carry them | Unix permissions at best | signed commits, but every status change is a trunk commit | forge identity, but agents run with the same `gh` token |
| Cost to build | moderate: sync, merge, verify | small, but `configure` assumes `state` sits under the checkout (`STATE.relative_to(HOME)`) | small, but it reverses the design and floods the trunk with status commits | large: a second state model next to the files |

**Verdict: A.** It is the only option that keeps the files, keeps working offline, has a real compare-and-swap (a rejected push), and gives approvals somewhere to carry a signature. B is fine for a team on one shared host, but it offers nothing for trust or history and isn't worth a second code path. C puts queue churn into code review and makes worktrees disagree about the queue. D replaces ergon's model instead of sharing it.

## Recommendation in brief

- `[shared]` in `.ergon/config.toml` turns it on. `<state>/` becomes a git worktree of an orphan branch, `ergon-state`, so every command still reads and writes the same files.
- Every mutating ergon command makes one local commit on that branch. `ergon sync` fetches, merges with ergon's own field-level rules, and pushes. Only humans and the dispatcher sync. Workers and agent shells never push.
- **IDs:** allocated optimistically over local and last-fetched remote state. A task that was never published is renumbered on sync if its ID was taken. A task must be published before it can be approved, and only approved tasks can be cited in commits, so an ID that any commit cites never changes.
- **Conflicts:** `status` is compare-and-set. A change applies only if the task is still in the status it moved from. Otherwise the first push wins and the loser is told. `## Notes` merges as a union of lines. Other fields and the brief merge three-way; on a real conflict the remote wins and the local version is saved and reported.
- **Dispatch claims** a task by pushing `ready → doing` before launching a worker, and an epic's breakdown by pushing a `breakdown:` claim on the epic, so two dispatchers never run the same task or break down the same epic.
- **Approvals are signed commits.** In shared mode `approve` makes an SSH-signed commit with an `Ergon-Approve: T-NNN <digest> category:<category>` trailer. The digest covers the brief, so editing an approved brief needs a new approval. The approval fact for a task is its brief digest plus its canonical category (T-649): `T-NNN sha256:<hex> category:<category>`, the same line in shared mode's `Ergon-Approve:` trailer and in `[signing]`'s approval message (an epic's line stays digest-only). The canonical category is what `tasks.category` reads: empty or unknown is `feature`, case and spaces don't count. An approval verifies only while both the digest and the canonical category equal what was signed, so any relabel un-approves the task (`bugfix` to `chore` as surely as `feature` to `bugfix`), and a parent's corrective mandate holds only for the category its verified signature records; `check` says `category changed after approval` when the brief is as signed and only the category moved. The category stays outside the brief digest, so the digests decisions sign (accept, reject, close, answer, pin) are unchanged. Hard cut: an approval line without a category, the format before T-649, grants nothing (`check` says it is in the old format), with no migration or dual-format mode; decision lines beside it still verify, and an open task approved before it is re-approved by hand. `ergon approve` prints the category it signs. A task counts as approved only if a commit signed by a key listed in `.ergon/approvers`, read from the remote trunk, approves its current digest. Dispatch, `next` and `check` verify that. The `approved:` field becomes a display copy.
- **Two-person rule:** `[[two_person]]` rules, matched like `[[accept]]`, require approvals from two different signers before a task leaves `proposed`. A rule's `signers` asks for more.
- **Config from the remote trunk (T-073):** `[shared]` and `[[two_person]]` are read from `.ergon/config.toml` as it stands on the trunk last fetched from the remote (`refs/ergon/trunk`), like the approvers file, not from the working tree. See "Layout and config".
- **Approval by inheritance only where a signature delegates it (T-486).** In local mode a worker's non-feature FOUND follow-up (a bugfix, refactor or chore with declared, unprotected touches, within `follow_up_depth`) goes straight to `ready`, approved by inheritance from the task that found it (SKILL.md, "The one rule"). In shared mode it stays `proposed` by default. An approval here is a signed commit over one task's digest, and a parent's signature can't vouch for a task that didn't exist when it was signed, unless the signed brief says so. A task's `follow_ups: [bugfix, chore]` (a list of category names: `bugfix`, `refactor` or `chore`) is in its digest, so whoever approves the task signs the intent "follow-ups of this task in these categories may inherit approval". Such a follow-up goes `ready` with an `auto` stamp only when its `source:` parent's brief lists its `category:`, the parent's own approval verifies (every signature `[[two_person]]` asks for), the parent was approved by a human, the follow-up itself matches no `[[two_person]]` rule, and the local-mode conditions hold. An `auto` stamp holds no key to delegate with, so `follow_ups:` delegates to direct children only (only a corrective chain passes on past one, below), and `check` flags `follow_ups:` on an auto-approved task. All of this is decided in one place, `tasks.decide_inheritance` (T-562), for every path that files a follow-up and every check that holds an `auto` stamp. It runs structure, hard exclusions, authority (this delegation, the parent's verified signature, `follow_up_depth`), then intent (the category), and returns `inherit`, `needs_human` or `invalid` with reason codes such as `undelegated`, `inherited_parent` or `parent_unverified`. A `[[two_person]]` match is a hard exclusion, so no delegation carries past it. The decision is deterministic and grants nothing by itself: every `inherit` traces back to a verified human signature on the parent's brief. An agent's own classification (its `CATEGORY:` line) is input it reads last, never authority. `needs_human` is not a ban: it only means no signature already covers the task, which waits at `proposed` for its own. The stamp and its `approved` history row name the delegated category and the parent's signed digest (`auto bugfix follow-up of T-1 (root T-1, Pavel 2026-12-03, delegated bugfix by follow_ups: of sha256:1a2b3c4d)`; history fields `delegated` and `parent_digest`), so a later review can hold what landed to what was signed. Dispatch, `next`, `check` and sync's restamp count an `auto` stamp while that delegation holds, and treat it like any unsigned stamp otherwise. `follow_ups:` is a human's to write: `ergon set` refuses it, the guard refuses an agent's edit that adds, changes or removes it (a new task file arriving with one included), and adding or editing it after approval changes the digest, so the task needs approving again. The approve command prints it with the brief it signs. `follow_ups_default = ["bugfix", "chore"]` in `.ergon/config.toml` (T-498; names outside those three are refused when the config loads) presets the field: every path that files a feature task (category `feature` or empty: `ergon new task`, breakdown TASK blocks, FOUND lines, `ergon learn`, `ergon import`) writes `follow_ups: <the list>` into it, and `ergon new task --no-follow-ups` leaves it out. The config only presets what is written. The field in the digest is what delegates, so the approver sees it with the brief and can narrow or delete it before signing, and a later change to the config moves no signed task. It is written in local unsigned mode too, where it is inert, so a task filed before a switch to shared mode or `[signing]` carries it. A preset lands only on features, which never inherit approval, so it never sits on an `auto` stamp; a FOUND task filed with no category that `fill` later labels and that then inherits loses the preset (a different list a human wrote stays, and `check` flags it as before). The guard's refusal of agent edits to `.ergon/config.toml`, and an agent shell's `ergon new` reading the main checkout's config only, keep the list a human's.
- **Intent relations (T-642).** In a signed mode the follow-up's **intent relation** to its parent's mandate decides too (T-642). When dispatch files a bugfix, refactor or chore follow-up (a FOUND line, a diagnosis fix, `fill`'s second chance), one no-tools haiku call classifies it as one of `completion`, `correction`, `containment`, `preservation`, `hardening`, `maintenance` (relations a mandate can cover) or `deviation`, `expansion`, `weakening` (which never inherit, in any mode, at any depth, whatever the category). The classifier reads only digest-covered brief text of both tasks (title, touches, What, Done when; never Notes, run logs or worker output), and its answer is written as `intent: <relation> <key>`, the key binding it to both briefs' digests: any edit of either makes it stale, and the field is its own cache. An error, a timeout, or a reply that isn't exactly one relation word writes nothing, and a follow-up with no current relation approves nothing (`unclassified`). What a signed mandate covers: a `follow_ups:` delegation covers every relation above `deviation` for the categories it lists; a human-signed bugfix, refactor or chore covers its own `correction` and `containment` follow-ups of those categories with no `follow_ups:` at all (the corrective mandate), and `ergon approve` prints that reach (`mandate: ...`) under the brief it signs. Past an auto-approved hop, approval passes on only while every hop up to the signed root is a `correction` or `containment`, within `follow_up_depth`: one other verdict anywhere up the chain ends it. The relation is input, never authority: hard exclusions run first, and only a verified human signature at the root grants anything. The stamp names the relation at each hop (`auto bugfix follow-up of T-2 (root T-1, intent T-2 correction > T-3 containment, Pavel 2026-12-07, corrective mandate of sha256:1a2b3c4d)`), and so does its `approved` history row (`intent`, `intent_chain`, plus `mandate` and `root_digest` for a corrective mandate), which the run summary and the task's page show with the stamp, so a review can compare the signed intent to what landed. `check` fails an `auto` stamp whose relation is missing, stale or no longer covered (so stamps made before T-642 in a signed mode need a human's approval). `intent:` is dispatch's alone: `ergon set` and the guard refuse an agent's write of it. In unsigned local mode nothing is classified; a stated never-inherit relation still stops inheritance there.

## Design

### Layout and config

```toml
[shared]
remote = "origin"            # a remote name or URL. Use a private repo if the code repo is public
branch = "ergon-state"       # orphan branch holding items/ and epics/
# approvers = ".ergon/approvers"   # git allowed_signers file, read from <remote>/<trunk>

[[two_person]]               # optional, repeatable; matched like [[accept]]
tiers = ["opus"]
touches = ["server/auth/**"]
# signers = 3                # optional: different approvers needed, 2 or more (default 2)
```

**Which copy counts (T-073).** Both tables turn approval checks on, so anyone who could edit the working tree's `.ergon/config.toml` could turn them off. They are read where the approvers file is: from `.ergon/config.toml` on the trunk as last fetched from the remote (`refs/ergon/trunk`, refreshed by `sync` and `approve`). The working tree's `[shared]` is the bootstrap: it names the remote for the first fetch, and it is used while the fetched trunk has no `[shared]` (a project turning shared mode on, before the config is merged upstream). Once the fetched trunk has `[shared]`:

- its `[shared]` (remote, branch, approvers) and its `[[two_person]]` rules are the ones used. If the working tree's differ, each command prints one warning and goes on with the fetched ones. A rule merged upstream applies from the command after the next sync, even in a clone whose working tree lacks it.
- a clone whose `<state>/` is joined to the state branch stays in shared mode if its working tree loses `[shared]`, and prints why. It doesn't drop to unsigned local mode, where a `ready` task with no signature would count as approved. A clone that never joined reads its working tree as before.
- the first command a clone runs in shared mode this way writes a marker, `ergon/shared.json` in the repository's git directory (`.git/ergon/shared.json`), holding the fetched `[shared]` and `[[two_person]]` (T-485). While it is there the clone stays in shared mode even if `refs/ergon/trunk` is deleted, `<state>/.git` is removed or `state =` points somewhere else. With the trunk ref gone it uses the marker's tables, says so, and no approval verifies (there is no approvers file to check against) until `ergon sync` fetches the trunk again. The guard refuses agent commands that write or delete `refs/ergon/*` or the marker, in local mode too.
- leaving shared mode takes removing `[shared]` from the trunk upstream, then a sync: once the fetched trunk's config has no `[shared]`, the marker goes. Deleting the marker by hand also leaves shared mode on that clone.

`[signing]` (local mode, below) is read from the committed local trunk in the same spirit.

- `<state>/` (default `.ergon/tasks/`) stays gitignored on the trunk and becomes a git worktree of `ergon-state`, so `ITEMS`, `EPICS` and `parse`/`dump` don't change. It sits inside the main checkout the way `.ergon/worktrees/` already does.
- The state branch has its own `.gitignore` for `runs/`, `items/.lock` and `conflicts/`. Run logs hold transcripts and costs per machine, so they stay local. `stats` and `report` stay per machine.
- **Privacy.** Publishing the queue publishes every brief and every Note. If the code repo is public, an `ergon-state` branch on the same remote is public too. `remote` can be the URL of a separate private repo, and `sync --init` warns when the remote is the same one the trunk tracks or can be read without logging in, and asks before pushing.
- Turning it off: remove `[shared]`. The worktree stays as plain files, and ergon reads it as local state again.

### Sync, and what gets pushed

- Every command that changes state (`new`, `set`, `tidy`, `approve`, `reject`, `accept`, `close`, `import`, and dispatch's status moves) commits its change locally on `ergon-state`, under the existing `state_lock`. The message is short (`set T-015 status ready->doing`). Hand edits to task files are committed by the next ergon command or by `sync`. These local commits need no network.
- `ergon sync`: under the lock, commit any pending edits, `git fetch <remote> <branch>`, merge (next sections), push. If the push is rejected because someone pushed in between, it fetches and merges again, a few times at most. It prints what the merge changed and anything it had to refuse.
- **It merges, never rebases.** Approvals are signed commits, and a rebase would rewrite them and drop the signatures. The merge commit's tree is computed by ergon. It is not git's text merge.
- **Who pushes.** `sync` refuses inside agent shells (`CLAUDECODE` / `AI_AGENT`, like `approve`) and on a `task/` branch. An interactive agent's `new` or `set` is committed locally and published at the human's next `sync`. Nothing an agent does leaves the machine until a human syncs. `approve`, `choose`, `answer`, `accept`, `reject` and `close` sync before and after, and `ergon review -i` syncs once before the queue and once at the end, also when the person quits early. A failed sync keeps the decision and names `ergon sync`. They do this since they already run only in a human's terminal. Dispatch syncs for its claims. That means dispatch in shared mode must be started by a human, which is how it is used today anyway. The guard gains two refusals: `ergon sync` from an agent, and git writes inside the state worktree.
- The README now says "No code is ever pushed; in shared mode ergon pushes the state branch".

### ID allocation

Today `next_id` is `max + 1` over local files. Two people offline both make `T-016`.

Options considered:

| | How | Problem |
|---|---|---|
| Reserve on create | `new` pushes a counter bump before writing the file | every `new` needs the network, including dispatch filing FOUND lines and blocked-task follow-ups under the lock |
| Per-person namespaces | `T-PS-016`, `T-016.ps` | breaks every ID regex (`TRACKER_ID`, `cited_tasks`, `CITE`, map links), branch names and habit |
| Leased blocks | each clone leases 20 IDs by push | offline creation fails once the lease runs out; gaps; more state |
| **Optimistic, renumber unpublished** | `max + 1` over local ∪ last-fetched remote; on sync, renumber local tasks whose ID was taken | an ID can change until it is published |

**Recommended: optimistic with renumbering**, made safe by one new rule. **In shared mode, `approve` and `start` refuse a task or epic that isn't published yet.** They sync first, so in practice they publish it. The commit-msg hook already refuses commits that cite an unapproved task. So an ID that might change can't be in any commit or on any branch name. Renumbering only ever touches local, proposed, unpublished files.

On sync, a local task is a collision if its ID isn't in the merge base, exists on the remote, and the remote file isn't the same task. Ergon gives it the next free ID and rewrites:

- the file name and `id:`,
- `depends:` in every local task that names it (`file_human` adds such a dependency to the blocked task),
- `source:` of tasks filed from it.

It doesn't edit tracked repo files. It searches the map cards and the `log` for the old ID and prints each hit, so a human can fix the `→ task` links. Sync's output lists every renumbering (`T-016 → T-019`). Epics are handled the same way.

### Concurrent edits to one task

The merge is per task, keyed by `id:` rather than path, so a task one side moved into an epic folder still pairs up. Ergon never deletes task files, so there are no delete/modify cases. For each task changed on both sides since the merge base:

| Part | Rule |
|---|---|
| `status` | Compare-and-set. Each local status change records the status it moved from (in the commit message, or as the merge-base value). It applies only if the remote still has that status. Otherwise the remote wins (it pushed first), the local move is dropped and reported, and a Note records it (`- 2026-11-09 sync: dropped dana's ready->blocked, remote had moved to doing`). |
| `approved` | Not merged as text. It is recomputed from verified approvals (below). |
| `accept` | Sticky toward `yes`: if either side has it, the result has it. Only a human takes it off, and that is a one-sided edit. |
| `title`, `tier`, `touches`, `depends`, `epic`, `tier_why`, `source` | Three-way per field. If both sides changed a field differently, the remote wins and the result is reported. A tier or touches change after approval changes the digest, so the task needs approving again either way. |
| `## Notes` | Union of lines in time order. Notes are append-only by convention, and dispatch, reject and sync all only append. |
| Rest of the body (What, Done when) | Three-way text merge (`git merge-file`). On a conflict the remote wins, the local version is saved to `<state>/conflicts/<ID>-<time>.md` (local only) and reported. |

Why "remote wins" and not something smarter: the remote side is what the team has already seen and maybe acted on. Every loss is printed, and none is silent. The costly race, two workers on one task, is prevented up front by claims, not repaired by the merge.

### Dispatch claims

- Before launching a worker, dispatch syncs and moves the task `ready → doing` with a local commit, then pushes. If the push is rejected, it fetches and merges. If the compare-and-set now fails because someone else claimed the task, it skips it.
- **Breakdowns are claimed too** (T-130). An approved open epic with no tasks has no status to move, so dispatch claims its breakdown with a field on the epic, `breakdown: <user>@<host> until <UTC deadline> (<nonce>)`, committed and pushed before the agent launches. The field merges three-way, which makes it compare-and-set: each claim is a value of its own, so when two clones claim from the same tip both sides changed it and the remote's stands. The clone whose claim the merge dropped doesn't start the breakdown (`claimed  breakdown E-NNN  another dispatcher claimed it first`). Nor does a clone whose merge brought in tasks for the epic or an edit that un-approves it; it takes its claim off and pushes that. A clone that syncs and finds a live claim leaves the epic alone and says who holds it (`claimed  breakdown E-NNN  another dispatcher holds it (dana@laptop until …)`), and `--dry-run` says the same instead of `would run`. If the claim can't be pushed, it is taken off locally and no agent launches, so nothing is spent. When the breakdown ends, however it ends (tasks filed, blocked, crashed, killed by Ctrl-C), dispatch takes the claim off and pushes that, so a failed run doesn't hold the epic. That clone's `breakdown` history row still stops its own dispatch from running the epic again, as in local mode, but another clone may try it once. A dispatcher that dies outright leaves its claim, and the claim lapses at its deadline: the call's `--timeout` plus 15 minutes for filing and pushing. Clocks that disagree by more than that slack can make a claim lapse early or late. A human clears a stuck claim sooner by deleting the `breakdown:` line and syncing. Before filing, dispatch checks that it still holds the claim, and files nothing if it doesn't. `ergon breakdown E-NNN` by hand neither takes nor checks a claim.
- **Diagnoses are claimed too** (T-373). A block's diagnosis (T-337, one opus call) is claimed the same way: before the call, dispatch writes `diagnosing: <user>@<host> until <UTC deadline> (<nonce>)` on the blocked task, commits and pushes it. Task fields merge three-way, so it is compare-and-set like the breakdown claim. Another dispatcher that sees a live claim skips the task (`claimed  diagnose T-NNN  another dispatcher holds it (…); not started`). The claim is released when the call ends, however it ends: dispatch removes the field and pushes that. It is also released if its push fails, or if the claim's merge brings in a change that makes the block no longer diagnosable or a newer block. The deadline is dispatch's `--timeout` (default 60 minutes) plus 15 minutes, the same slack as a breakdown claim, so a dispatcher that dies leaves a claim that lapses then. A human clears a stuck claim sooner by deleting the `diagnosing:` line and syncing. Only dispatch in shared mode takes or checks it; `ergon diagnose T-NNN` by hand neither takes nor checks one.
- `--watch` syncs on every scan, which is also how it sees tasks a teammate approved.
- `done`, `blocked` and `review` are pushed when the task lands or stops. FOUND and blocked-task follow-ups are new proposed tasks, renumbered on sync if needed.
- **Held for review on someone else's machine.** `task/<ID>` branches stay local, so only the clone that ran dispatch can `accept`. `check`'s "in review but branch is gone" error should apply only in that clone. Dispatch records which clone holds the branch (for example `held: <user>@<host>` in the Note it already writes), and other clones show "held on dana@laptop". Pushing task branches so anyone can accept would be a separate decision. It would push code, so it is out of scope here.
- Epic branches are code branches and still shared through the team's normal git flow. `set`'s "status changes only from the epic's branch" check only sees local branches. A teammate without that branch isn't stopped. That stays a speed bump, and it is noted in the docs.

### A dependency's code (T-887)

A task's status travels on the state branch at once, but its code moves only when a human pulls it. A trial with two clones showed the gap. Clone A landed T-001 on its own `main` and pushed only the state branch. Clone B synced, launched T-002, which depends on T-001, from a `main` without T-001, and landed it. Nothing warned.

- **The landing record.** When dispatch or `accept` lands a task, `land()` writes `landed: <commit> <branch>` on the task file. The commit is the branch's tip after the merge. The field travels with the state branch and merges three-way like any other field. It is outside the brief digest, so writing it never un-approves the task. Only ergon's landing writes it: `set` refuses it, and the guard refuses an agent's edit of it.
- **The hold.** In shared mode a done dependency with a record counts only once its code is in this clone. Two local branches count: the dependent task's base and the branch the dependency landed on. The code is there when the branch contains the recorded commit. It is also there when a commit on the branch cites the dependency's ID, because a rebase or a squash makes a new commit. Commits on the state branch never count, though they cite task IDs too.
- **A human pulls the code.** Dispatch never fetches or merges code. It checks the hold on each scan, and prints `held  T-002  waits for T-001's code, which landed on main as …: pull main` once per hold. A fetch alone does not lift the hold, since the code must be on a local branch. After a human pulls it, the next scan launches the task.
- **Every reader agrees.** The check is in `deps_done`, so `next`, `board`, `dispatch --dry-run`, `ergon serve` and the release of blocked tasks all see the same hold. `board` marks the task `waits on T-001's code`.
- **No record, no hold.** A dependency with no record is judged by its status, as before. That covers human tasks, `report_only` tasks, tasks closed by hand and tasks that landed before T-887. A record that can't be read holds the task until a human fixes it or removes the line.
- **Companion repos are not checked.** Only this repo's commit is recorded. A task that also landed in a companion repo records no companion commit, so a human pulls the companion's trunk as before.
- **Local mode** writes the record but never reads it, so it launches what it launched before.

### Trusting approval stamps

Today `approved: <git user.name> <date>` is free text. On one machine the trust boundary is "my machine, my agents", and the CLI, guard, lint and commit hook are speed bumps inside it. Once shared, a stamp on my machine may have been written on yours. `user.name` is self-asserted, and push access doesn't tell a human from an agent, because agents run with the human's credentials.

Options considered:

- **Trust push access** (branch protection on `ergon-state`). This adds nothing over today: any agent with a shell can push.
- **Approve through the forge** (a PR against the state branch, reviewed). This is real identity, but it puts a PR round-trip behind every approval, and `gh` tokens are just as reachable by agents.
- **Signed approval commits, verified against a reviewed allowlist.** Recommended.

How it works:

1. **Approvers.** `.ergon/approvers` is a git `allowed_signers` file (`pavel@… namespaces="git" ssh-ed25519 AAAA…`), committed on the trunk. Ergon reads it from `<remote>/<trunk>`, not from the working tree, so changes to it go through the team's code review and branch protection. A local agent edit, or a dispatched task merged into the local trunk, doesn't count until it is merged upstream. Projects should also `[[protect]]` it with `min_tier = "human"`.
2. **Digest.** `approve` computes a digest of what is being approved. For a task that is `id`, `title`, `tier`, `touches`, `accept`, and the whole body except `## Notes`, normalised: every section (What, Done when, `## Options` with its `Chosen:` line, and any other, such as an `## Approach`), and any text above the first heading. So changing the choice after approval, or adding a section with new instructions, invalidates the stamp. Fields that weaken or define a gate count too, each only when set, so a task without them keeps its old digest: `verify:` (it replaces the runtime gate), `prove: no`, and a harden task's `harden:` incidents (as a set) with its `harden_layer:` (`static` when unset), `suppress_ok:` (as a set), and `follow_ups:` (as a set, see above). After approval, adding an incident, dropping one or moving the proof to another gate needs a new approval. `ergon learn` adds incidents only to `proposed` harden tasks, so it never un-approves a task, but it does make a first approval of a two-approval task stale (see below). For an epic brief it is `id`, `title`, and the whole body except `## Notes` the same way: Why, When it's done, Goal, Out of scope, Constraints, any other section (the breakdown agent reads all of it), and text above the first heading. `status`, `depends`, `epic` and Notes are left out of both. Dispatch adds dependencies to blocked tasks, an added dependency only holds work back, and dispatch and sync append to Notes (Notes still reach the worker, but only as context, never as instructions: see [What a worker takes as instructions](#what-a-worker-takes-as-instructions-t-478)). A heading is a `#` or `##` line, as `sections` reads them; a `###` line is text in the section above it. The `Rejected <date>: <reason>` and `Closed <date> as …` lines that `reject` and `close` append are not left out: they land under Notes when Notes is the last section, and in the last section otherwise, where they count.

   **Two versions (T-071).** Before T-071 the digest (v1) covered only the What, Done when and Options sections of a task, and the Why, When it's done, Goal, Out of scope and Constraints sections of an epic; a section added after approval reached the worker without un-approving the task. v2 covers the whole body except Notes. A brief whose body has nothing but those v1 sections and Notes, and nothing above its first heading, gets its v1 digest, which then covers everything v2 would, so every approval signed before keeps verifying, in both modes. A brief with any other section, or text above the first heading, gets its v2 digest: adding one to an approved brief un-approves it, and approving it again signs the v2 digest. Signed lines name the version: `sha256:<digest>` for v1, `sha256v2:<digest>` for v2, and a line counts only for the version it names (the v2 document also carries `"v": 2`, so no v1 digest equals a v2 one). The stamp becomes `approved: Pavel Sinelnikov 2026-11-08 sha256:3f2a9c1e` (or `… sha256v2:3f2a9c1e`). There is no `#` in it, because `parse` treats ` #` as a comment.
3. **Signed commit.** In shared mode `approve` makes its state commit with `git commit -S` (SSH signing, git 2.34+) and a trailer per task or epic brief: `Ergon-Approve: T-015 sha256:3f2a9c1e… category:bugfix` (`sha256v2:` for a v2 digest), or `Ergon-Approve: E-003 sha256:…` for an epic, with no category. `accept`, `reject` and `close` sign theirs too (`Ergon-Accept:` and so on), so the record of human decisions is verifiable. Only approvals gate execution.
4. **Verification.** A task counts as approved only if some commit on `ergon-state` both
   - has a good signature (`%G?` = `G`) from a key in the approvers file, checked with `git -c gpg.ssh.allowedSignersFile=<that file> log --format=…`, and
   - carries an `Ergon-Approve` trailer for that task (or epic) whose digest matches its brief as it is now.

   Dispatch checks this before launching, `next` hides tasks that fail it, and `check` reports them (`T-015: brief changed after approval, or approval not signed by an approver`). The `approved:` field is a convenient copy that `sync` rewrites from the verified set. Editing it by hand does nothing.

   **Verdict cache (T-072).** Each commit's signature verdict is cached in `<git common dir>/ergon-approval-verdicts.json`, keyed on the commit SHA and on the approvers file (with the ssh-keygen path). Only commits the cache lacks are verified again. Deleting that file forces a full check on the next command, which is slower but changes no result.

   Epics use the same check. An epic's approval is signed and verified like a task's, with the epic's own digest. If an open epic's approval fails, `next` offers none of its tasks, dispatch neither starts them nor breaks the epic down, and `check` reports `E-NNN: open, but its approval doesn't verify`. Epic approvals are the human's `ergon approve E-NNN`, run in a terminal.
5. **What this stops.** A teammate's agent, or a compromised clone, that writes `status: ready` plus a plausible stamp and pushes it. Editing an approved brief to say something else, which today keeps its stamp. A "merge" that invents an approval: trailers live in signed commits, not in the merged files.
6. **What it doesn't stop.** An agent that can use the human's signing key. If the key sits unlocked in an `ssh-agent` with no confirmation, an agent in that shell can sign. The docs should say to use a key that needs a touch or a confirmation (a hardware key, `ssh-add -c`, a password manager's agent with a prompt). That turns the signature into proof a human was there, which is stronger than today's `/dev/tty` check. Denial is also possible: anyone with push access can drop or reset tasks. Branch protection against force pushes on `ergon-state` limits that, and the history keeps it visible.

**Old epics (the exemption, local mode only).** An epic from before epics were approved has no `approved:` stamp. In shared mode an open epic counts as approved only if a signed approval of its current brief verifies, stamp or no stamp (T-124). So an open epic with no stamp is refused, whether it is from before epics were approved or was pushed by a clone without the guard: `next` offers none of its tasks, dispatch neither starts them nor breaks it down, the commit-msg hook refuses commits citing them, and `check` reports `E-NNN: open, but its approval doesn't verify: no signed approval …`. A human runs `ergon approve E-NNN` on it. That approves its brief again, as for a stamp that doesn't verify, and writes a signed stamp; naming the epic once more approves its proposed tasks. Before upgrading a shared project, approve its old open epics that way, or their tasks wait until someone does. A done epic is checked only if it has a stamp, since nothing is opened or broken down from one. `restamp` (run by `sync`) leaves epic stamps alone: what verifies decides, so a stamp is only the copy `approve` wrote.

In local mode without `[signing]` (below) nothing can verify a stamp, so the exemption stays there: an open or done epic with no stamp counts as approved, `check` doesn't report it, and `ergon approve E-NNN` on it approves its proposed tasks. What protects local mode is that nothing new becomes unstamped and open: `new epic` writes `proposed`, `set` won't move an epic out of `proposed`, and the guard refuses an agent's new or open epic brief.

In local mode, nothing changes unless the project opts in to `[signing]`.

### Signed approvals in local mode (`[signing]`, T-210)

Local mode had the same gap with less around it: an approval is `status: ready` plus a stamp in a gitignored file, and the only things between an agent and a forged one are the CLI's agent-shell check and the guard, which runs in Claude Code only. Codex, Cursor or a guard bypass could write one, and nothing downstream could tell.

```toml
[signing]
approvers = ".ergon/approvers"   # the default
```

Options considered: a local-only state branch (shared mode with no remote), which would reuse `sign_state` and the commit-based `Approvals` unchanged but turn `<state>/` into a worktree; recording the digest in local stamps unsigned, which catches an edited brief but not a forged stamp; and **detached signatures, chosen**:

1. **Signing.** `approve` (and `a` in `review -i`) signs one message with `ssh-keygen -Y sign -n ergon` and the key `user.signingkey` names: a line `<ID> sha256:<digest>` (`sha256v2:` for a v2 digest) per task or epic brief it approves, the same value as shared mode's `Ergon-Approve` trailer. It is the same digest as in shared mode (item 2 above): the whole body except Notes, with v1 approvals of briefs that have only the v1 sections still verifying. One approval is one signature, so a key that needs a touch needs one touch however many tasks it approves. The message and its `.sig` go to `<state>/approvals/<time>-<pid>.txt`, which ignores itself (`<state>/approvals/.gitignore`). Before writing anything, `approve` checks that the signature verifies; if it can't sign, or the key isn't listed, it refuses and nothing changes. The stamp names the digest, as in shared mode.
2. **Approvers.** The same `allowed_signers` format, read from the trunk as committed in this repo (`refs/heads/<trunk>`), never from the working tree. Lines may say `namespaces="ergon"` or nothing; a `namespaces="git"` line (shared mode's) doesn't verify an approval. With `[signing]` the file is a gate file, so dispatch refuses a branch that changes it unless the task's approved `touches:` names it; projects should also `[[protect]]` it with `min_tier = "human"`.
3. **Verification.** `gitops.LocalApprovals` has the interface shared mode's `Approvals` has, so `next`, `check`, dispatch, the commit-msg hook, `epic_problem` and `approve`'s "approve again" all apply the same rules: a task in `ready`, `doing`, `review` or `blocked`, and an open epic, count as approved only if a file's signature verifies (`ssh-keygen -Y find-principals`, then `-Y verify` in the `ergon` namespace) against the approvers file and the file approves the brief's current digest. The messages are shared mode's: `no signed approval`, `brief changed after approval`, `approval not signed by an approver`. A file is verified the first time a task it names is asked about, once per command.
4. **What stays as in shared mode.** No approval by inheritance unless the finding task's signed brief delegates it in `follow_ups:` (see "Approval by inheritance only where a signature delegates it"): a bugfix, refactor or chore follow-up stays `proposed` otherwise. Open epics without a verifying approval are refused, stamp or no stamp. The two-person rule still needs `[shared]`, and `[signing]` with `[shared]` is an error, since shared mode always signs.
5. **Fails closed.** No `ssh-keygen`, no approvers file on the trunk, a garbled or unlisted signature: nothing verifies.
6. **What it doesn't stop.** As in shared mode, an agent that can use the key. The docs say to use one that needs a touch or a confirmation. And locally the trunk is only as safe as what can commit to it: an agent that commits its own key to the trunk in an interactive session, or points `trunk` in the working tree's config at a branch it made, gets that read. Both leave commits behind; a dispatched branch is stopped by the gate-file check, an uncommitted edit by reading the trunk. Deleting files in `<state>/approvals/` only un-approves. The `approved` history row names the file that signs each approval (`signature`).
7. **Turning it on and off.** Existing stamps have no signature behind them, so `check` reports every open task and epic until a human approves them again. Once the trunk's committed `.ergon/config.toml` has `[signing]`, that table is the one read: deleting it or repointing `approvers` in the working tree changes nothing, so turning it off takes a commit to the trunk, like changing the approvers file. Then the old stamps count as before.

### Signed decisions in local mode (`[signing]`, T-229)

With `[signing]` on, approvals were signed but the other human decisions weren't: an agent that could write `<state>/` could still mark a held task `done`, drop a task, answer its own question or pin a task first. Now `accept`, `reject`, `close`, `answer` and `pin` (and the drops and answers in `review -i`) sign too. Without `[signing]` they behave exactly as before and sign nothing.

T-782 removed the `pin` verb, with the `ergon pin` command and the `pin:` field. What this document says about pins is design history. Nothing signs or checks a pin now, and an old signed `pin` line causes no warning. Such a line still counts as a signed line that names its task (point 5).

Options considered: a file per decision under `<state>/decisions/<verb>/`; signing only `reject` and `close`, the decisions that end work; and **the approvals format with a verb per line, chosen**:

1. **Signing.** Each command signs one message with the same key, namespace and checks as `approve`, written to `<state>/approvals/` beside the approvals: an `at <UTC time>` line, then `<verb> <ID> sha256:<digest>` for each task it decides (`accept`, `reject`, `close`, `answer` or `pin`). Approval lines stay `<ID> sha256:<digest>`. The command checks that it can sign before it asks anything, and signs before it writes anything. If signing fails, nothing changes. `accept` signs every acceptance before it lands anything. The history row of each decision (`accepted`, `rejected`, `closed`, `answered`, `pinned`) names its file (`signature`).
2. **What a digest covers.** Each digest covers what the decision did, as the task file shows it afterwards, so it can be worked out again from the file: for `accept`, `close` and the `reject` of a proposed task, the status it ended in and the brief digest, taken after the command appended its `Rejected` or `Closed` line, so the reason is signed when that line lands outside Notes. A decision signed over a brief's v1 digest (every decision before T-071) still verifies after the brief turns v2, proving what it proved then. For the `reject` of a task in review, the Note that sends it back, which the next worker is told. For `answer`, the session it resumes and the answer as dispatch reads it back. For `pin`, `first`, `last` or `clear` and the message's signed time. The newest signed pin counts, so copying an old pin file under a newer name changes nothing.
3. **What doesn't take effect.** `gitops.LocalApprovals.decision_problem` says which of a task's decisions doesn't verify. `check` reports each one, with the shared mode wording: written by hand, not signed by a key in the approvers file, or the task changed after the signed decision. `problem()` includes it, so for a task in `ready`, `doing`, `review` or `blocked`, `next` leaves the task out and dispatch skips it, as for an approval that doesn't verify. The commit-msg hook also refuses a commit that cites the task. The cases are:
   - an `answered:` mark with no signed answer of that session and answer;
   - a ready task whose last Note is a `review: rejected by …` Note with no signed rejection, or is still dispatch's hold for `ergon accept` (moved out of review by hand);
   - a `pin:` that isn't what the newest signed pin set, including a signed pin removed by hand.

   A `done` task that needed acceptance (`accept: yes` or an `[[accept]]` rule) needs a signed `accept` or `close --as done`, and a `dropped` task needs a signed `reject` or `close --as dropped`. Without one it doesn't count as finished: its epic doesn't finish (`epic_complete`), and tasks that depend on a done one wait (`deps_done`). A done task that didn't need acceptance needs nothing, since dispatch lands those itself and agents may `set` a task from `doing` to `done`.
4. **Confirming one.** For an open task, the human runs the command again: `ergon pin`, or puts the task back as it was (in review, or blocked and asking) and runs `accept`, `reject` or `answer`. For a done or dropped task, `ergon close <ID> --as <its status> --reason R` closes it again where it is, and that signs it. With `[signing]`, `close` skips a done or dropped task only if its decision verifies.
5. **Turning it on.** A task that was done or dropped before is held to a signed decision only if it was approved under signing (its stamp names a digest, or a signed line names it) or was filed on or after the day `[signing]` was first committed to the trunk's config. So the old done and dropped tasks aren't reported. Open tasks are re-approved when signing is turned on anyway (T-210). After that, `check` also reports a pin, an `answered:` mark or a rejection Note from before, until a human confirms it.
6. **What it doesn't stop.** As for approvals, an agent that can use the key. Also: an agent that forges a drop or an acceptance of a task approved before `[signing]` and filed before it was committed, and that also strips the digest from the stamp and deletes every signed file naming the task, leaves nothing to check against. A drop or acceptance by hand still takes the task out of the queues. It just doesn't finish its epic or unblock anything, and `check` reports it. Epic drops aren't checked: a human drops an open epic by editing it. A rejected epic brief is signed, for the record.

### What a worker takes as instructions (T-478)

Notes are outside every digest, so anyone who can write a task file, and in shared mode any clone that pushes to the state branch, can add one. So no Note is an instruction to an agent on its own say-so. A dispatched worker's prompt takes its instructions only from:

- **The brief.** The task file without its `## Notes` sections, split exactly as the digest splits it, is shown as the task: what an approval covers, and nothing else.
- **A reviewer's veto**, from the task's last `review` history row with `verdict: fail` (its `reason` and `log`), not from the Note dispatch wrote for it. A row counts only for the last attempt: a later `worker_end` or `approved` row for the task ends it.
- **A diagnosis**, from the task's last `diagnosed` history row (its diagnosis, next step and log), not from the `diagnosis:` or `diagnosis next:` Note, with the same cut-off.
- **A human's send-back and answer**, read from Notes (`review: rejected by …`, and the question round with its `answer by …` line), because under `[signing]` or in shared mode dispatch runs the task only when the signed `reject` or `answer` covering them verifies (`decision_problem`, above). In unsigned local mode nothing verifies them, as nothing verifies an approval there.

The Notes follow in a separate block, between random fence markers a Note can't close, headed as context: written by ergon and by hand, not part of what was approved, and where they conflict with the brief or the instructions above them, those win. A retry is pointed at the branch's commits and those instructions, not at the Notes. The breakdown agent's prompt splits an epic's file the same way.

History (`runs/history.jsonl`) is local to a clone. A retry dispatched where the row is missing, in another clone or after `runs/` was cleared, quotes no veto and no diagnosis, says so, and shows only the Notes block; it never falls back to quoting the Note as an instruction. Dispatch itself still reads two control marks from the last Note (a regate or conflict round after `accept`); that is about dispatch's control flow, not about what the worker is told.

### Two-person rule (optional)

```toml
[[two_person]]
tiers = ["opus"]                 # and/or touches = [...]; both given means both must match
signers = 3                      # optional: how many different principals; 2 when left out
```

- Only available in shared mode, since it needs verified, distinct identities.
- `signers` (T-895) is a whole number, 2 or more. Any other value is a config error that names the rule. It can only raise the count. A task that matches several rules needs the highest `signers` among them. It is read from the fetched trunk with the rest of the rule, and the marker keeps it too.
- Upgrade ergon in every clone before a rule gets `signers`. An older ergon ignores the field and moves the task to `ready` after two approvals.
- A matching task needs `Ergon-Approve` trailers for its current digest from **two different principals** in the approvers file. One person with two keys is one principal.
- The first `approve` makes its signed commit and adds a Note (`approved by Pavel (1 of 2)`). The task stays `proposed` and `approved:` stays empty. The second approval moves it to `ready` and writes the stamp with both names. `ergon review` shows "1 of 2: Pavel" so the queue says who is still needed.
- The rule is matched against the task as it is at each approval. Retiering a task into or out of a rule changes its digest, so earlier approvals no longer count either way.
- The commit-msg hook must then treat a `proposed` task as unapproved even if it carries a stamp. Today it checks only that `approved:` isn't empty (`commit_msg_reason`). The two-person task fixes that.
- Possible extension, left open: for matching tasks that also need acceptance, `accept` must be signed by someone other than the person whose clone dispatched the task.

### Changes to existing commands

| Command | Shared-mode change |
|---|---|
| `init` | unchanged. New: `sync --init` creates the orphan branch from current local state and pushes it. On a fresh clone, `sync --join` makes the worktree. **Built differently:** it refuses if `<state>/` already holds task files (folding them in with renumbering isn't built); move them out, join, and refile |
| `new`, `import`, `set`, `tidy` | commit locally; IDs over local ∪ remote |
| `approve`, `review -i` | sync, refuse unpublished, sign, check the two-person rule, sync |
| `accept`, `reject`, `close` | sync, sign, sync |
| `next`, `board`, `show` | read local state; `next` hides tasks whose approval doesn't verify; `board` shows the time of the last sync; `next` leaves out a task whose dependency's landed code this clone lacks, and `board` marks it |
| `check`, Stop hook | also: approvals verify, no unresolved renumbering, review-branch check only in the holding clone |
| `dispatch` | claims via push; `--watch` syncs per scan; refuses inside agent shells; holds a task until this clone has its dependencies' landed code |
| commit-msg hook | unchanged rule, except a stamped `proposed` task is unapproved |
| guard | refuses `ergon sync`, git writes in the state worktree, and git commands that repoint the `[shared]` remote or the remote the trunk tracks (`git remote set-url`, `remote.<name>.url`, `url.<base>.insteadOf`, also by `-c`, `--config-env` or `GIT_CONFIG_*`), or change `branch.<trunk>.remote` / `merge` (`git branch -u`, `git push -u`, `git config`, `-c` / `GIT_CONFIG_*`), from agents. A speed bump: the approvers file is read from the trunk fetched from that remote, and a write straight into `.git/config` still gets past it |

### Rollout

1. One person runs `ergon sync --init`. It warns if the remote is public or is the trunk's own remote, and asks for confirmation.
2. They add `[shared]` and `.ergon/approvers` in a normal reviewed commit.
3. Teammates pull, run `ergon sync --join`, and set up SSH commit signing.
4. **Built differently:** `--join` refuses a `<state>/` that already has task files. Approved local tasks that collide with published IDs are reported, not renumbered. Their IDs may already be in commits, so a human resolves them with `close` or by refiling.

## Open questions

- ~~Should local mode also record and check the brief digest?~~ Answered by `[signing]` (T-210): opt-in, signed, verified like shared mode's approvals. Without it local stamps are as before.
- ~~Should `accept`, `reject`, `close`, `answer` and `pin` be signed in local mode too?~~ Answered by T-229: with `[signing]` they sign a `<verb> <ID> sha256:<digest>` line into `<state>/approvals/`, and a decision by hand doesn't take effect (choosing was covered already, since the `Chosen:` line is in the digest).
- Should accepting a two-person task require someone other than the dispatching person?
- Should `sync` run automatically after every mutating human command, or stay explicit? This design keeps it explicit, plus the human-only commands and dispatch, which sync themselves.
- Task branches held for `review` stay local. Letting others accept would mean pushing code.

## Follow-up tasks

Filed as `proposed`, in dependency order:

1. T-016: shared state branch and `ergon sync` (layout, local commits, fetch/merge/push, who may push).
2. T-017: collision-free IDs: allocation over remote state, renumbering unpublished tasks, refusing to approve or start unpublished ones.
3. T-018: field-level merge rules for `ergon sync`.
4. T-019: dispatch claims and review-branch locality in shared mode.
5. T-020: brief digest and signed, verified approvals.
6. T-021: two-person rule.
7. T-022: docs: SKILL.md and README for shared mode.
