# Shared mode and signed approvals

Part of the ergon guide: `SKILL.md` (next to this file) says when to read it.

**Exception: shared mode.** With `[shared]` in `.ergon/config.toml` the task files are a worktree of an
orphan state branch (`ergon-state`) that a team keeps in step with `ergon sync`. Everything above
still holds on each machine, and in this mode the state branch is the one thing ergon pushes (never
code). Rules for agents:
- **Never run `ergon sync`, and never push.** Only a human syncs, plus dispatch for its claims.
  `sync` and git writes in the state worktree are refused in an agent shell and on a `task/` branch.
  Your `ergon new` / `set` is committed locally on the state branch and goes out at the human's next
  sync.
- **IDs of unpublished tasks can change.** If a teammate took the same ID, sync renumbers the local
  task that was never published (and its `depends:` / `source:` links). Approving or starting a task
  syncs it first, so an ID cited in a commit never changes. Don't cite a `proposed` task's ID
  anywhere durable.
- **Approvals are signed.** A human's `approve` makes an SSH-signed commit whose trailer names the
  brief's digest. A task counts as approved only if a key in `.ergon/approvers` (read from the
  remote's trunk) signed its current brief, so editing an approved brief un-approves it, and writing
  `status: ready` or an `approved:` stamp yourself does nothing. `next`, `check` and dispatch verify
  it.
- **Two-person rule.** A task matching a `[[two_person]]` rule needs two different approvers. After
  the first it stays `proposed` with a Note (`1 of 2`); `ergon review` shows who is still needed.
  A rule's `signers = 3` asks for three, and the highest count of the rules a task matches wins.
  Every clone must upgrade ergon first: an older ergon ignores `signers` and counts two.
- **Concurrent status moves lose to the remote.** If someone else moved the task first, your move is
  dropped and a Note says so. Dispatch claims each breakdown the same way, with a `breakdown:
  <user>@<host> until <deadline> (<nonce>)` field it pushes on the epic before the agent launches
  and takes off when the breakdown ends. Another clone's dispatch that sees a live claim doesn't
  break that epic down and says another dispatcher holds it; a claim that can't be pushed launches
  nothing; a claim left by a dispatcher that died lapses at its deadline (its `--timeout` plus 15
  minutes). Never write or remove `breakdown:` yourself. A task dispatch holds at `review` is
  accepted only from the clone that holds its branch (`held: user@host`).
- **A dependency counts once its code is here.** Landing writes `landed: <commit> <branch>` on the
  task file, and the record travels with the state branch. A done dependency with a record holds its
  dependants until this clone has its code on the dependant's base or the branch it landed on. That
  branch must contain the commit, or a commit that cites the dependency's ID. Dispatch prints `held`
  once, names the branch to pull, and never pulls code itself. Never write or remove `landed:`
  yourself: `set` and the guard refuse it.

**Signed approvals in local mode (`[signing]`).** A project can have shared mode's signed approvals
without sharing anything, and a new one does: a human's `ergon init` writes `[signing]` into a new
`.ergon/config.toml` and installs the commit-msg hook unless given `--unsigned`, then prints the key and
approvers-file steps (it makes no key and commits no approvers file: those are the human's).
`ergon init` is human only: it refuses in an agent shell and writes nothing, so never run it; if a
repo has no `.ergon/config.toml`, ask the human to run it. An existing `.ergon/config.toml` is never rewritten.
Init also wires the approval guard into each of Codex, Gemini, Cursor and Devin it finds (binary on
PATH or config folder), merging into the project's `.codex/hooks.json`, `.gemini/settings.json`,
`.cursor/hooks.json` or `.devin/hooks.v1.json` without dropping existing entries, and prints
`wired`, `already wired`, `not found` or `no pre-tool hook` per harness; undo by deleting the
`ergon hook guard --harness <name>` entry from that file. With `[signing]` in `.ergon/config.toml`, a
human's `ergon approve` (and `a` in `review -i`) signs `<ID> sha256:<digest>` for each task or epic
brief it approves (`<ID> sha256v2:<digest>` for a v2 brief, which covers the whole body except Notes)
with `ssh-keygen -Y sign` and their `user.signingkey`, into `<state>/approvals/`.
A task or an open epic counts as approved only if a signature from a key in the approvers file
(`[signing] approvers`, default `.ergon/approvers`, an `allowed_signers` file read from the trunk as
committed, never the working tree) covers its current brief digest. So, as in shared mode: writing
`status: ready` or an `approved:` stamp yourself does nothing, editing an approved brief un-approves
it, and a signature by an unlisted key doesn't count. `next` leaves such a task out, dispatch skips
it, the commit-msg hook refuses a commit citing it, and `check` says why. Follow-ups stay `proposed`
(no approval by inheritance), unless the finding task's signed brief lists their category in
`follow_ups:` (T-486, `approval.md` condition 5). It fails closed: no `ssh-keygen`, no approvers file, or a bad
signature means nothing is approved. The approvers file is a gate file: never change it, never write
in `<state>/approvals/`, and never touch `[signing]` in `.ergon/config.toml` (once committed to the trunk,
the trunk's copy is the one read anyway). The human's key must need a touch or a confirmation (a
hardware key, `ssh-add -c`), so that an agent in their shell can't sign; a key unlocked in an agent
with no prompt makes the signature prove nothing.

## Fields that weaken a gate

The two fields that weaken a gate are the other way round: a task's `verify:` (it replaces the
runtime gate, and `verify: true` passes anything) and `prove: no` (it skips the red-on-base proof).
`ergon set` refuses `verify=` and `prove=no`, and the guard hook refuses an agent's file edit that
adds, changes or removes `verify:` or sets `prove: no` (local mode has no digest to catch it), so a
human writes them by editing the file, and both are in the brief digest, so writing one on an
approved task un-approves it until a human approves it again. A harden task's `harden:` and
`harden_layer:` are the same kind: a harden task skips the red-on-base proof and the layer picks the
gate its own proof runs, so `set` refuses both (any value, clearing included), the guard hook
refuses an agent's file edit that adds, changes or removes either, and both are in the digest (only
when it names incidents). `suppress_ok:` (the files a task may add a suppression marker to, see the
weakening check) is the same kind again: `set` refuses it, the guard refuses an agent's edit that
adds, changes or removes it, and it is in the digest as a set (only when it names a file). A task
with none of these keeps the digest it had before they counted, so existing signed approvals still
verify. `ergon fill` writes a blank category on a task of any status, so one run backfills old
tasks; `ergon stats` counts done tasks per category.
