# Dispatch: verify, review, landing and blocks

Part of the ergon guide: `SKILL.md` (next to this file) says when to read it.

The rest of dispatch (launching, workers, questions, limits, overlap) is in `dispatch.md`.

## After the worker: verify and review

- **Verify.** An optional `verify = "<shell command>"` in `.ergon/config.toml` (a task's `verify:`
  frontmatter overrides it) runs in the task worktree after the done checks and before any merge,
  with a 15-minute timeout. A non-zero exit or timeout blocks the task: the last lines of output go
  in Notes, the full output in `<state>/runs/<ID>-<time>-verify.log`, and the worktree and branch
  stay. No key, no check. Keep `#` out of a task's `verify:` value (frontmatter treats ` #` as a
  comment).
  - **Layers.** `[gates]` in `.ergon/config.toml` takes `static` (lint, types, import boundaries) and
    `runtime` (tests). They run in that order and stop at the first red; `verify` is an alias for
    `runtime`, and a task's `verify:` overrides `runtime` only. Each red feeds the verify rounds
    below (counted per task, not per layer) with its layer named in the prompt, and the `verify`
    history row carries `layer`. The worker prompt lists the gate commands, and `--dry-run` prints
    them.
  - **Gate slots.** `[gates] jobs = N` lets at most N gate commands run at once in this checkout
    (default: no limit). Each task gate, gate on a merge, gate on the base and prove or harden
    proof takes a slot, and a REPRO takes none. A gate prints one line when it starts to wait, and
    its time limit starts once it has a slot. A gate stopped while it waits gives no verdict, as a
    killed gate does. Each slot is an flock under `<state>/runs/dispatch/gate-slots/`, so the
    system frees it when its holder dies.
  - **Decisions.** A worker ends with one `DECIDED: <what> — <why> — <evidence>` line per choice it
    made that the brief left open (evidence is a pointer: `file:line`, a commit, a command's
    result), parsed like `FOUND:`. A choice that changes behaviour a user would notice and that the
    brief didn't settle is a `QUESTION:`, not a `DECIDED:`. Dispatch records a `decided` history row
    per worker run that has any (`decisions: [{what, why, evidence}]`, `round`; a run with none
    records nothing), lists every line so far in the reviewer's prompt, and carries them across a
    usage-limit stop like FOUND and EVIDENCE. The reviewer fails a branch whose DECIDED line settles
    user-visible behaviour the brief left open, naming the line. `ergon serve`'s `/t/T-NNN` lists
    each run's decisions, escaped.
  - **Evidence.** A worker may end with `EVIDENCE: <path in worktree> — <what it shows>` lines (test
    output, screenshots, recordings), parsed like `FOUND:`. Before the gates' review, dispatch
    copies each file (regular files inside the worktree only, no symlinks, 5 MB cap, 20 files) to
    `<state>/runs/<ID>-evidence/` and records an `evidence` history row (`files`, `refused`). The
    reviewer prompt lists the files with their captions and tells the reviewer to read them; `ergon
    serve`'s `/t/T-NNN` shows them (images inline, other files linked through `/runs/`, all
    escaped). `evidence: yes` on a task, or an `[[evidence]]` rule in `.ergon/config.toml`
    (`tiers`/`touches`, matched like `[[accept]]`), makes evidence required: a done with none goes
    to a fix round that uses up `verify_rounds`.
  - **Weakening check.** The cheapest way past a gate is to edit the gate, so before `static` a
    deterministic check reads the branch's diff against its base (`git diff <base>...task/<ID>`, and
    each companion's against its trunk). Three things count as weakening: changing a **gate file**
    (`[gates] protect = ["ruff.toml", ".eslintrc*", "tests/arch/**"]`, fnmatch patterns where a
    directory covers what's under it and a pattern with no `/` also matches that name in any
    directory; `.ergon/config.toml` is always one; list every file your gate commands read, such as a lint
    script or the `pyproject.toml` that holds rules), and **changing or deleting a kept
    reproduction** (a file under `<[gates] repros>/` that exists on the base, vetoed unless
    `touches:` names that file; a harden task adding its own new reproduction is unaffected, T-161),
    and **adding a line that matches a suppression regex** (`[gates] suppress = ['# noqa',
    'eslint-disable', '@pytest\.mark\.skip']`, TOML literal strings; none by default) in any file. A
    gate-file change is allowed only where the task's `touches:` names that file: the path itself (a
    companion file as `<name>/<path>`), or the protect pattern it falls under, written the same way.
    A directory or a wider glob doesn't count. An approved task naming the file is a harden task. An
    added marker is vetoed in every file, named or not, unless the task is a harden task (`harden:`
    set) whose `touches:` names that file (T-118): most of what an ordinary task edits is in its
    `touches:`, so naming alone would let it silence a check in nearly any file it changes.
    `harden:` is human-only, like `touches:` (`set` and the guard refuse it, and it is in the brief
    digest), so a worker can't opt itself in. An ordinary task with a real need for a marker (a
    re-export's `# noqa: F401`) gets it from `suppress_ok: [<file>, …]` (T-160): a marker added to a
    file it names passes, harden task or not, and `touches:` needn't name the file. It names files
    one at a time, as `touches:` names a gate file (a companion file as `<name>/<path>`): a
    directory or a glob exempts nothing, and `ergon check` refuses a glob. It exempts the marker
    only: a gate file it names is still a gate file `touches:` must name, and a kept reproduction is
    still checked. It is human-only like `harden:` (`set` and the guard refuse it, and it is in the
    brief digest), so a worker that needs one ends with a `FOUND:` line and a human writes it. One
    exemption needs no `touches:` entry: a harden task's own reproduction, `<[gates]
    repros>/<incident id>.patch` for each id in its `harden:` (as at launch, and approved: see
    below), in the main repo, passes the gate-file and marker checks (T-121). It is the incident's
    bad diff, so it may hold the very marker the incident was about, or sit under a protect pattern,
    and no one can name it before the proof asks for it. Only those files: another file under
    `repros`, or the same file from a task without that id in `harden:`, is checked as usual, and
    one the base already keeps is still a kept reproduction that `touches:` must name. The check
    reads the task as it was at launch, like `accept`, so a worker that edits its own `touches:` to
    cover the change gets nowhere in that run. Nor in a later one: only the `touches:` a human
    approved count. Each `approved` history row records the task's `touches:` as approved, and a
    launch records them on its `dispatched` row when no row since the last approval has (a task
    stamped by hand, or approved before rows held them). An entry added to the file after that (the
    guard refuses the edit; this holds when it was bypassed, and in local mode, where no brief
    digest notices) exempts nothing: its finding says the entry came after the approval. A human who
    widened `touches:` by hand runs `ergon approve <ID>` again, which in local mode re-approves a
    `ready` or `blocked` task whose `touches:` gained an entry (shared mode's digest un-approves it
    anyway). The record only narrows: an entry counts only if the task file names it too. `harden:`
    is recorded beside `touches:` on the same rows and read back the same way (T-162): only an id a
    human approved makes the task a harden task for the marker check and exempts its own
    reproduction, so an id added to the file after the approval exempts nothing (its finding says
    so) until `ergon approve <ID>` runs again, which in local mode re-approves a `ready` or
    `blocked` task whose `harden:` gained an id too. `suppress_ok:` is recorded and read back the
    same way: a file added to it after the approval exempts nothing (its finding says so) until
    `ergon approve <ID>` runs again. The check is on what lands; guarding gate files against edits
    at the tool call is the guard hook's side (T-069). A veto records a failed `verify` row with
    layer `weaken` and its `findings`, saves an incident, and goes into a verify fix round that
    tells the worker to revert the change to each file and, if the rule itself is wrong, to say so
    on a `FOUND:` line. These rounds use up `verify_rounds` like any red gate. Unfixed, the task
    blocks with the findings in Notes. The worker prompt lists the gate files and markers up front.
  - **Incidents.** Whenever a layer above static catches something (a red runtime gate, a review
    `fail`, a weakening veto, a human `reject` of a task in `review`), dispatch or reject saves
    `<state>/runs/incidents/<ID>-<time>.patch` (`git diff <base>...<tip>`; a companion's diff goes
    in `<ID>-<time>-<name>.patch`) and `<ID>-<time>.json` (`task`, `layer`, `reason`, `log`, `base`,
    `tip`, `tier`), and records an `incident` history row naming both. They stay when a fix round
    goes green: they are the mistake in a form a check can run against. Saving is a `git diff` only,
    so `reject` stays fast and offline.
  - **Harden tasks.** A task with `harden: [<incident id>, ...]` turns those incidents into a
    deterministic check (a lint rule, an import boundary, a type, an arch test), never a sentence in
    a doc or a prompt, and lands only once dispatch has proved the check catches them. Its
    `touches:` names the gate files it changes, and any file it adds a suppression marker to, so the
    weakening check lets them through. Its worker prompt lists the incidents (layer, reason, patch
    path) and the proof. After the gates pass on the branch, in a scratch worktree
    (`<worktrees>/<ID>-harden`, removed after), dispatch runs the `harden_layer:` gate (`static` by
    default, or `runtime`) on: each incident's patch applied to the branch (plainly, else a 3-way
    merge), which must go **red**; the same patch applied to the branch's merge-base, without the
    check, which must be **green**, or the red proves nothing about the check (the replay is broken,
    or an older gate already flags it); and the merge-base with only the branch's gate-file changes
    (`[gates] protect`) and no patch, which must be **green**, so the check flags the incident and
    not code already there (a branch that rewrites existing code to pass its own check fails this;
    fix that code in a task of its own). A patch that can't be replayed both ways is reported, never
    passed: the worker is asked for a minimal reproduction, a `git diff` against the branch that the
    check must flag, committed at `<[gates] repros>/<incident id>.patch` (default `.ergon/repros`).
    The proof replays it where the incident's patch can't be, and it lands with the task as the
    check's test. Since a harden task may change gate files, one that adds a check can quietly
    weaken an older one, so once its own proof holds, dispatch replays **every other reproduction
    kept on the merge-base** (`<[gates] repros>/*.patch`, the tests earlier harden tasks landed, the
    base's copy of each) on the branch with the same gate. Each must still go **red**. One that
    stays green while the gate is red with it on the base (and green on the base alone) is a miss:
    the proof fails, naming the reproduction and the gate. One that no longer applies is reported as
    `stale`, and one the gate doesn't catch on the base either (another layer's) or that the base
    can't judge (red alone) as `inconclusive`; neither fails the proof. This costs one gate run per
    kept reproduction on every harden task (one that stays green also runs on the base with it, and
    the base alone runs once), and `--dry-run` counts them. A miss (its own or a kept one's), an
    unreplayable patch or a red base goes into a fix round that shares `verify_rounds`; rounds out,
    the task blocks with the findings in Notes. A missing incident (they stay in the clone that saw
    them) with no reproduction, or no gate for the layer, blocks at once. Each proof records a
    `harden` history row, and its output goes to `<state>/runs/<ID>-<time>-harden.log`. Only the
    main repo's patch is replayed, not a companion's. `ergon check` refuses a `harden:` entry that
    isn't an incident id and a `harden_layer:` other than `static` or `runtime`.
  - **Red-on-base proof.** A green runtime gate proves little if the branch's tests would pass
    without its change. `[gates] tests = ["tests/**", "**/*_test.go"]` names the project's test
    files (fnmatch like `protect`, except that a pattern with no `/` matches a file or directory
    name at any depth, and a leading `**/` matches at the root too). When a branch adds or changes a
    file matching it, after the gates go green dispatch makes a scratch worktree
    (`<worktrees>/<ID>-prove`, always removed) at the branch's merge-base with its base, overlays
    only the branch's test files (added, changed and deleted, by path with `--no-renames`: a renamed
    test is the old path deleted and the new one added, and a shared fixture counts if it matches),
    and runs the runtime gate there. It must go **red**. Green (or a timeout, which proves nothing)
    goes to a fix round that shares `verify_rounds`: "your tests pass without your change; make one
    fail on the base". A worker that ends that round `RESULT: blocked — outside: <why>` (no
    behaviour to pin: docs, a refactor) waives the proof for the rest of that dispatch at no round's
    cost, and the task's Notes say why. A branch that changes no test file, or only deletes tests,
    skips it. So does a task with `prove: no` (read as at launch), a tier not in `[gates]
    prove_tiers` (default every worker tier; `[]` turns it off), a harden task (its own proof
    replays its incidents), and a project with no runtime gate. Each run records a `prove` history
    row and writes `<state>/runs/<ID>-<time>-prove.log`; a green-on-base run counts as a `prove`
    catch in the trust pyramid, and `stats` prints the proof's runs, time and the share of the limits of the fix
    rounds it sent back. The worker prompt says the proof will run, and `--dry-run` names it.
  - **Learn.** `ergon learn [--since YYYY-MM-DD] [--model sonnet] [--budget PCT] [--dry-run]` turns
    recurring incidents into proposed harden tasks. It sends one agent call without tools, from an
    empty folder (the same call `quiz` and `grade` make): every incident no task's `harden:` cites
    yet, newest first, at most 40 (`--since` drops older ones); the open `proposed` harden tasks;
    and the policies file and the worker rules, as prose a check could replace. A cite from a closed
    task counts too: a dropped harden task is a no, not a prompt to propose it again. Incident text
    is fenced as data. The reply is mistake classes. Each class has its incidents, the lowest layer
    that could catch it (`constraint`, `static`, `runtime`, `review`, `human`), a sketch of the
    check judged by the smallest-thing rule and, when one check meets it, a `single` key (why no
    second check does), filed as the task's `single:` line with no options; only when two or more
    checks meet it, a `crux` (what the choice turns on; an optional `settled_by` key, the fact whose
    answer picks the option, is filed under the crux as `Settled by:`) and 2 to 4 peer alternative
    checks at that layer as `options` (objects with `lens`, `approach`, `optimizes_for`, `gives_up`,
    `regret_if`, and optional fact keys in snake case: `example_strength`, `example_weakness`,
    `touches`, `tier_fit`, `leaves_behind`, `undo_cost`, `upgrade_path`, `assumes`, `checked`,
    `precedent`, `you_ll_notice`, `done_when_changes`; one per lens, none
    recommended; a set that fails the lens checks is left out of the task with a Notes line), a
    title, a tier and touches. A new task writes a valid set (trimmed, capped at 4) as its
    lens-format `## Options` in lens order, so approving it waits on `ergon choose`; a class with
    neither options nor a `single`, or a set with recommendation wording, a repeated lens or a
    missing field, is still filed with no `## Options` and a Notes line saying neither was offered
    and naming the problems. A class that joins an open task never changes that task's `## Options`
    (a `Chosen:` line may name one): its lens entries go in the Notes only. Each class becomes one
    `proposed` task with no epic, filed the way FOUND lines are: `source: learn`, `harden:` its
    incidents, tier `sonnet` unless the class says otherwise, and `harden_layer:` the gate the proof
    replays on (`constraint` counts as `static` when a static gate is set, else `runtime`). A
    `review` or `human` class has no gate to replay on, and its fix (a policy, an `[[accept]]` rule)
    is a human's to write, so it is filed human-tier with no `harden_layer:`. A class naming an
    offered proposed harden task adds its incidents to that task's `harden:` and a line to its Notes
    instead of filing a new task. Joining changes that task's brief digest (`harden:` is in it), so
    an approval in progress goes stale; only proposed tasks are joined, so an approved one never
    changes this way. Filing a new task changes no signed approval. A class of one incident is filed
    only at `review` or `human`; any other waits, uncited, for a second of its kind. The reply is
    trusted only for incidents that were asked about, each claimed once. A class with an unknown
    layer, no usable incident or a title that wouldn't survive frontmatter is refused with a
    warning. A `[[protect]]` minimum raises a class's tier. A reply that isn't a JSON object with a
    `classes` list files nothing, warns and exits non-zero. Each run that asks writes
    `<state>/runs/learn/learn-<time>.json` (incidents asked, the reply, what it filed, the cost) and
    a `learned` history row. It asks only when an uncited incident is waiting that no earlier
    successful run asked about, so a rerun costs nothing until something new is caught. It only
    proposes, so agents may run it. With `learn = true` in `.ergon/config.toml`, dispatch runs it when the
    run ends (not after a Ctrl-C), and with `--watch` from each scan that finds a new incident (in a
    `--jobs` slot, one at a time). The call counts toward the rolling provider cap. A failure only warns, and `--dry-run` lists it as
    `would run  learn`.

    With a concept map (`concepts` in `.ergon/config.toml`), learn also groups incidents by component. An
    incident's components are the ones in its task's `concepts:`. `ergon learn` and `--dry-run`
    print the count of incidents per component, most first. An incident whose task has two
    components counts under both. An incident with no task, or whose task is in no component,
    counts under "not in the map".

    Each incident in the prompt has a `components:` line. Without a map, or with a map that has no
    component, learn prints and sends neither.
  - **Verify rounds.** A red verify goes back to the worker, inside the same dispatch, up to
    `verify_rounds` times (`.ergon/config.toml`, default 2; 0 blocks on the first red, as before). The
    worker's session is resumed (or a fresh worker started, by the same rules as review fix rounds)
    with the last ~200 lines of output and the full log path, then the done checks and verify run
    again. Rounds out: the task blocks with the last output in Notes. **Premise round** (T-384, from
    pstack's attack-the-premise): once the worker attempts in one dispatch have failed the same gate
    twice (the first attempt counts; a gate is a verify layer, `static`, `runtime`, `weaken`,
    `prove`, `harden` or `evidence`, or `review`), the next fix round's prompt adds a section
    telling the worker to suspect the premise, not the fixes: write the one sentence every failed
    attempt assumed, run something whose result would differ if it were false, and either fix from
    what that showed or end `RESULT: blocked — premise: <what it found>`, which blocks the task like
    any other worker block, with that reason in Notes. With the default `verify_rounds = 2` this is
    fix round 2, the third attempt. Its `worker_end` row carries `premise: true`. Different gates
    count apart: one red `runtime` then one review fail gets no premise round.
  - **`outside:`.** A worker that finds the failure isn't caused by its branch (a flaky test, a
    broken trunk, a missing tool) changes nothing and ends `RESULT: blocked — outside: <why>`. That
    attempt doesn't use up a round: verify reruns once as it is. Green lands the task (Notes record
    the reason). A second red blocks it, and dispatch runs the failing gate once on a clean worktree
    of the base. Red there too: it files a `proposed` **sonnet** task "Make <layer> gate green on
    <base>" (the log and the worker's reason in What, `source:` the blocked task) and the blocked
    task depends on it; a second blocked task on the same base and layer joins the open fix task
    instead of filing another. Green there (flaky or environmental): it files a `human` task with
    the worker's reason and both logs, the way any `RESULT: blocked` does. This is sclaude's
    regression rule.
- **Review.** Opt-in: `review = ["easy", "medium"]` in `.ergon/config.toml` lists the worker tiers whose
  branches a reviewer has to pass before they land. No key means no review. After `--escalate`, a
  task is reviewed if either its own tier or the one that finished is listed, since the lower tier's
  commits are still on the branch. The reviewer is one tier above the tier that finished, capped at `hard`. It runs after verify and before any merge.
  Both CLIs run the same read-only reviewer in the task worktree, with the same prompt and agent file. Claude Code runs it with
  `dontAsk`, the read-only command list, guard and sandbox. Codex runs it in the read-only reader, as breakdown and diagnosis run.
  Its prompt holds the task file, the worker rules, and `git diff <base>...task/<ID>` plus each
  companion's diff (only the `--stat` past 100k characters). It also names each evidence file by its path.
  The reviewer runs no tests, because the gates already ran them. It reads the code and the evidence.
  - Only a last line of `REVIEW: pass` lets the task land. `REVIEW: incomplete — <what it could not judge>`
    blocks it for a human, as for a binary file the reviewer can't read. Anything malformed blocks it at once: no
    such last line, output that isn't JSON, an error, a timeout or kill, or a reviewer that moved
    the branch or left tracked changes. That leaves no findings to fix, so no fix round runs.
  - **Measured claims.** The reviewer fails a task whose Done when holds a measured number when its
    commit message gives that number from a single run, or gives no run count, range or error count.
  - **REPRO.** A finding survives only when a run proves it, on both CLIs. A `REVIEW: fail` that claims a defect
    (a missed Done when, a bug, a test that doesn't test what it claims) carries, on the lines
    before it, `REPRO: <shell command>` and `EXPECT: <what the output shows when the task is
    right>`; one no run can prove (out of scope, secrets, frontmatter edits, disabled checks, a
    mislabelled FOUND line) carries `REPRO: none — <which out-of-bounds rule>`. After a fail with a
    command, dispatch makes a scratch worktree at the branch tip (`<worktrees>/<ID>-repro`, always
    removed, timeouts included), runs the command there with `sh` under an OS sandbox, the gates'
    environment scrubbed of credentials and the gate timeout, and keeps the fail only when it exits
    non-zero: that fail goes to a fix round, its reason followed by the exit and the rerun's output.
    A command that exits 0, times out, can't run (exit 126 or 127), the guard refuses, went red after
    the sandbox refused it a write, a read or the network, or that changed the task's worktree or
    branch, and a fail with no `REPRO:` line, prove nothing: the task
    blocks with no fix round used, and Notes hold the reviewer's reason, why the rerun didn't prove
    it (with `EXPECT`) and the rerun's output, for you to read. `REPRO: none` goes to a fix round
    with no rerun. The command is the reviewer's text, so it runs only in the scratch worktree,
    never the task's own or the main checkout, and its output reaches Notes and later prompts only
    as one line between random `<<<output …>>>` markers labelled as data; the full output is in
    `<state>/runs/<ID>-<time>-repro[N].log`. The sandbox (`sandbox-exec` on macOS, `bwrap`,
    bubblewrap, on Linux) lets it write only in the scratch worktree, a temp directory of its own
    (`TMPDIR`, `TMP`, `TEMP` and `XDG_CACHE_HOME` point at it, removed after) and `/dev`. The task's
    worktrees, the main checkout and its `.git` (refs, objects, even the scratch tree's index), the
    state directory and `$HOME` are read-only to it, so the writes the guard hook refuses at the
    reviewer's own tool calls (task files, run logs and history, the refs approvals are checked
    against, the human-only commands) fail in it too. It also has no network but loopback, both ways
    (`sandbox-exec` allows only a localhost peer or bind, and unix sockets under the scratch tree and
    its temp; `bwrap` runs it in a network namespace of its own, `--unshare-net`), so a test that
    binds `127.0.0.1` still works and `curl example.com` fails; and it can't read the credential
    paths (`~/.ssh`, `~/.aws`, `~/.gnupg`, `~/.netrc`, `~/.git-credentials`, `~/.config/gh`,
    `~/.config/gcloud`, `~/.azure`, `~/.kube`, `~/.docker/config.json`, `~/.pypirc`,
    `~/.claude/.credentials.json`, the keychain files, and on macOS the keychain's `securityd`). Other
    reads stay open: toolchains read wide. Its environment is dispatch's minus every name that looks
    like a credential (`KEY`, `TOKEN`, `SECRET`, `PASSWD`, `PASSWORD`, `CREDENTIAL`, `AUTH`, … anywhere
    in it, and `ANTHROPIC_*`, `OPENAI_*`, `AWS_*`, `GITHUB_*`, `GH_*`, `SSH_AUTH_SOCK`, …); `PATH`,
    `HOME`, `LANG`/`LC_*`, the temp variables, `XDG_*` and other toolchain variables stay. Its log
    names what it dropped (names, never values), so a REPRO that needed one is diagnosable. Before
    any of that, the command passes the guard's Bash check, as the reviewer's own tool call would:
    a refused one (`ergon approve …`, a shell write naming `runs/` or a task file) never runs and
    blocks the task with no fix round. A red run whose output shows a denial (a refused write or
    read, `Operation not permitted`, `Read-only file system`, bwrap's `Permission denied`; a network
    it doesn't have, `Network is unreachable`, `Could not resolve host`; the keychain's refusal)
    blocks like a green one, so a fix round never chases the sandbox; a test that writes a cache
    under `$HOME` goes the same way. With no sandbox tool, or one that won't start (a probe runs
    `exit 0` under it first), the REPRO never runs: the task blocks as for a command that can't
    run. A project's own `.ergon/agents/task-review.md`
    should ask for the same lines (the review prompt reminds the reviewer too); without them every
    fail blocks for a human.
  - **Fix rounds.** A `REVIEW: fail — <why>` whose REPRO holds (above) goes back to the worker,
    inside the same dispatch, up to `review_rounds` times (`.ergon/config.toml`, default 2). Each fix round
    hands the reviewer's reason and review log to a worker on the same branch, waits for its
    `RESULT:` line, then runs the done checks, verify and the review again (fix round N is review
    round N+1). A worker that says done but committed nothing since the review blocks the task, and
    so does a `RESULT: blocked` (filing the human task as usual) or any failure in the checks or
    verify. A pass ends the loop: the task lands or waits for your accept as usual, and Notes record
    the vetoes it fixed. `review_rounds = 0` blocks on the first fail. The premise round (under
    **Verify rounds**) applies here too: with the default `review_rounds = 2`, fix round 2 after a
    second review fail gets the premise section.
  - **Resume or fresh.** For Claude Code, a fix round resumes the worker's own session (`claude -p --resume
    <session>`, same agent, permission mode and guard hook) only while its prompt cache is likely
    alive and its context is light: its transcript's last request is younger than
    `review_resume_secs` (default 3300, the hour's cache TTL less a margin) and held fewer than
    `review_resume_tokens` (default 80000). Resumed after that, the whole context would be sent
    again uncached, so a fresh worker costs less. Otherwise, and whenever the transcript can't be
    read, a fresh worker starts on the branch with the retry prompt (the veto and its log, plus the
    earlier attempt's commits). The history records which: `resumed`, or `dispatched` with `round`
    and `fresh_because`. From SClaude's `review_keep`.
  - **When the rounds run out** (or a Ctrl-C, or the cap stops them), the task blocks the way verify
    does: Notes hold the last fail first, with its review log
    (`<state>/runs/<ID>-<time>-review[N].json`), why no further round ran, then every earlier
    round's reason. The worktree and branch stay, no human task is filed, and `--escalate` doesn't
    retry it. To retry, move it back to `ready`. The new worker's prompt quotes the last veto and
    points at its review log, and the rounds start over.
  - Each review and each fix round's worker counts toward the rolling provider cap. Cost telemetry
    remains in the run summary, `stats` and `report`. Neither is counted as a run.
    `--dry-run` marks a reviewed task `reviewed by <tier> (up to N fix rounds)` and counts every call it may make: its worker, for a reviewed
    tier the review and two calls (a fix and a review) per fix round, one fix per verify fix round
    (`verify_rounds`), with or without a verify (a weakening veto or failed harden proof takes one
    too), with `--escalate` a second worker a tier up (counting the review if that tier is
    reviewed), and per conflict round (`conflict_rounds`) a worker plus the verify fix rounds and
    the review (with its fix rounds) that rerun after it. It sums the `--max` planned tasks with the most calls,
    so it is an upper bound whichever launch.
  - The reviewer is a second opinion, not a security boundary: it reads text the worker wrote, so a
    worker can try to talk it into a pass. Verify is the mechanical check.
  - The done checks, verify and review touch only the task's own worktree and branch, so they run
    outside the state lock. A slow one doesn't hold up other tasks landing.

## Landing, conflicts and blocks

- **Done** means the worker said so, left no uncommitted changes (in any tree), a commit on
  `task/<ID>` cites the ID, and verify and review (where set) passed, on the branch merged with its
  base if the base moved (see **Merge passes**), and no human acceptance is required (see Accept).
  Companion branches are checked first (no tracker ID if forbidden, clean merges everywhere), then
  merged into each companion's local trunk, then the task branch into its base. Then the worktrees
  and branches are deleted (companions first), the task goes `done`, and if it was the epic's last
  task the epic closes. Nothing is pushed.
  - **Merge passes.** The gates ran on `task/<ID>` as it was cut. If its base moved since (the
    base's tip isn't an ancestor of the branch, checked per repo: the task's own, and each
    companion's trunk) and the merge is clean (`git merge-tree`), landing would put a tree on the
    base that no gate has seen. So, after the gate passes and outside the state lock, dispatch
    merges the base in itself, in the task's worktree, with no worker: `git merge --no-edit -m
    "Merge <base> into task/<ID> (<ID>)"` (in a companion with `forbid_tracker_ids`, `Merge
    <trunk>`, no ID). Then it reruns the done checks, the weakening check and the gates (static,
    runtime) on the new tip. Review doesn't rerun unless a fix round follows, since the merge adds
    no code of the worker's. The landed task's Notes say `merged <base>, which had moved; the gates
    passed on the merge`. A branch whose bases haven't moved lands exactly as before: no merge
    commit, no extra gate run.
    - **A red gate on the merge** goes to a verify fix round, through the same fix loop and out of
      the same `verify_rounds` as the task's other verify rounds in that dispatch. Its prompt says
      the branch was green alone and went red merged with its base, names dispatch's merge commit,
      lists the base's commits since the fork (`git log --oneline <fork>..<base>`) and gives the
      gate output, as a verify round does; the worker fixes its side on top of the merge. `outside:`
      applies as in any verify round. Rounds out, the task blocks (`red since dispatch merged <base>
      into task/<ID>; it was green alone`), worktree and branch kept, and the base never holds the
      broken merge.
    - **Under the lock**, just before it lands: if a base moved again since the gates ran (another
      task landed meanwhile), the task goes back outside the lock for another pass, as conflict
      rounds do, up to `remerge_rounds` passes in all (`.ergon/config.toml`, default 3). Out of passes, it
      blocks: `the base kept moving: <base> moved again after N pass(es) …`, worktree and branch
      kept. With `remerge_rounds = 0` a branch whose base moved blocks at once. A pass that finds a
      conflict goes to conflict rounds. `--dry-run` says `gates rerun on its merge if its base
      moves`; the passes make no model calls themselves, but a red merge goes to a fix loop whose
      review rounds restart at zero, so the `--budget-total` estimate counts, per pass
      (`remerge_rounds`), the review and its fix rounds for a reviewed tier (the verify fix rounds
      are shared, counted under `verify_rounds`). It leaves out a fix call that uses no round: a
      verify worker answering `outside:` and a prove waiver.
  - **Conflict rounds.** A branch that won't merge cleanly into its base (or a companion's trunk),
    because the base moved while it was worked, goes back to its worker before it blocks, up to
    `conflict_rounds` times (`.ergon/config.toml`, default 1; 0 blocks at once for a hand merge, as
    before). Dispatch checks with `git merge-tree` after the gate passes, outside the state lock,
    and again under the lock just before it merges. On a conflict it resumes the worker's session
    (or starts a fresh one, by the same rules as fix rounds) with each conflicted repo's base, the
    base's tip, the conflicted files and the base's commits since the fork (`git log --oneline
    <fork>..<base>`). **The worker's contract:** in each conflicted worktree, `git merge <base>`,
    resolve only the conflicted hunks so that both sides' intent survives, and commit the merge
    citing the task ID (in a companion with `forbid_tracker_ids`, a message with no ID, since git's
    default names the `task/<ID>` branch). No rebase, no reset or force-move of the branch, nothing
    unrelated. A worker that can't reconcile the two sides ends with `QUESTION:` lines and `RESULT:
    asking`, or `RESULT: blocked — <why>` (which files a human task, as any worker block does).
    - **The checks** after it says done, per conflicted repo: the worktree is clean (no merge under
      way, no tracked changes), the branch tip is a merge commit with a parent on the base at or
      past the tip the worker was given, no line starting `<<<<<<< ` or `>>>>>>> ` is left in a file
      the branch changes from the base, and `git merge-tree` now merges cleanly. A miss blocks the
      task with that reason (no human task; worktree and branch kept). Then the done checks, verify
      and review run again on the new tip, since the resolution is new code; their verify and review
      fix rounds count on their own, apart from the conflict rounds.
    - **What the worker is shown of the other side.** Besides the base's commit subjects, the prompt
      lists the tasks that landed on the base since the fork (tracker IDs cited in `fork..base`
      commits; for a companion with `forbid_tracker_ids`, the `landed` history rows whose
      `companions` tip is in that range): each one's title, `## What` and `## Done when`, quoted
      line by line after `| ` so task text can't pass for the prompt's own structure, each section
      cut at `CONFLICT_SECTION_MAX` characters, at most `CONFLICT_TASKS_MAX` tasks and then a count
      of the rest. The worker must keep each listed Done when true after the merge, and ask
      (`RESULT: asking`) if both sides can't hold. The review that follows the round gets the same
      list and fails a resolution that drops one.
    - If the base moves again and the branch conflicts again (before the lock, or under it, when
      another task landed meanwhile), another round runs while `conflict_rounds` allows. Rounds out
      (or a Ctrl-C, or the `--budget-total` cap, as for fix rounds): the task blocks with the last
      conflict first, why no round followed, every earlier round's conflict, and `merge by hand`. A
      landed task's Notes say `resolved a conflict with <base> in <files>` for each round.
      `--dry-run` says `up to N conflict round(s) if its branch conflicts`, and the `--budget-total`
      estimate counts, per conflict round, a worker plus the verify fix rounds and the review (with
      its fix rounds) that rerun after it. A conflict round's worker log is
      `<ID>-<time>-fix<N>.json`, like a fix round's.
- **Closed while it ran.** `ergon close` takes a `doing` task, and the run doesn't stop: its worker,
  fix rounds and gates go on. But each time dispatch takes the state lock to land or settle the
  task, it first reads the task's status from disk (`close` writes it under the same lock). A `done`
  or `dropped` there is a human's decision, and the run ends on it: nothing merges into the base or
  a companion's trunk, no status, Notes line or follow-up is written over it, and the epic isn't
  finished by this run. The branches and worktrees stay; a `closed_while_running` history row
  records what the run would have done, and dispatch prints `closed T-NNN`.
- **Anything else is `blocked`,** with a line in `## Notes` giving the reason, the log in
  `<state>/runs/`, and the `claude --resume <session>` to inspect it. The worktrees and branches
  stay. Fix it, merge by hand, or move it back to `ready`; the next dispatch reuses the branches and
  tells the worker an earlier attempt exists. To merge by hand, run `ergon set T-NNN status=doing`,
  then `ergon set T-NNN status=done`. A task parked by the usage limit takes the same two steps, run
  by a human. If a companion merge landed but a later merge failed, the note says which landed.
  - **Diagnose.** `ergon diagnose T-NNN [--budget PCT] [--timeout MIN]` asks a read-only agent why the task blocked. It runs in the task's kept worktree at `<worktrees>/<ID>`, where `task/<ID>` sits
    as the worker left it, uncommitted files included; if that worktree is gone it runs in the main
    checkout and reads the branch through `git show`/`git diff`. It is read-only the way the
    breakdown agent is (see **Breakdown**): Read, Grep and Glob, Bash under `dontAsk` for `git
    log/show/diff/grep/ls-files/blame/status`, `ls`, `cat`, `head`, `tail`, `wc` and `grep` only,
    and the guard hook in read-only mode on every tool. Before and after the run ergon compares the
    `git status` of the main checkout (outside the state folder), of each companion checkout and of
    the task's worktree, a digest of each listed file's content, each tree's HEAD and the branch
    tips; if any changed, nothing is written. Its prompt holds the block's reason, the newest
    `blocked` history row, the task's brief and Notes, the tail of that run's log (and its stderr),
    the branch's `git log` and `git diff` against its base (the `--stat` past 60,000 characters) and
    the worktree's uncommitted files, and the worker rules. The logs, diffs and Notes are fenced
    with a random marker and labelled as data, never instructions. Its reply ends `DIAGNOSIS:
    <cause>` and exactly one of `NEXT: fix` (followed by one TASK block in the breakdown's format,
    checked by the same rules), `NEXT: retry — <the cause, which has passed>`, `NEXT: replan —
    <what a human must change>` or `NEXT: close — done | dropped — <evidence>`. ergon writes one Notes line, `diagnose: diagnosis: <cause>; next:
    <step> (block of <the blocked row's at>, <share>, log <path>)`, and a `diagnosed` history row.
    The checked TASK block is kept on the row. A reply with no NEXT line, more than one, a
    refused fix block, or a close with no evidence or with neither word is written as `next: none` with a `warning:`. A refused replan block files a fallback. Then, under the same
    state lock, ergon takes the next step and writes a `diagnose: diagnosis next: <what it did>`
    Notes line and a `diagnosis_next` history row. **fix:** the block is filed as a task in the
    blocked task's epic with `source: <blocked ID>`, and the blocked task's `depends:` gains it, as
    `file_gate_fix` does. It is `proposed`, or `ready` with an `auto …` stamp and an `approved` row
    by `auto` when `tasks.decide_inheritance` returns `inherit` (its `needs_human` verdict leaves it at `proposed`): the six conditions of a FOUND line (see **Approval
    by inheritance**). A feature or a fix with no `touches:` waits at `proposed`, and the Notes line
    says why. A block whose `depends:` leads back to the blocked task is not filed. **retry:** the
    task moves `blocked` → `ready` (a `status` row by `diagnose`) only if all of these hold: its
    approval holds (`tasks.approval_of`: a human stamp, or an `auto` stamp whose chain still holds);
    where approvals are signed, it verifies; its brief digest is the one its approval recorded (the
    last `approved` row's `digest`; for an approval from before rows held one, the first launch's
    `dispatched` row after it); and, when the block was a red gate (the `blocked` row's `gate`),
    that gate is green when rerun once on a clean worktree of the base (`base_gate_log`). Any other
    cause is the agent's word. A refused retry leaves the task blocked and says why. If the task
    still depends on an open task, the Notes line names it. The human task a worker's `RESULT:
    blocked` filed for this block (`file_human`, with `diagnose = false`) stays a dependency: a
    diagnosis doesn't close a question handed to a human. While that task is still `proposed`, the
    Notes line says the task waits on it and runs only once a human closes it or drops it with
    `ergon reject <it> --reason R`, and the `diagnosis_next` row names it as `human`. `ergon review`
    lists such a task under RETRIED, WAITING ON ITS QUESTION (ready, its retry for its newest block,
    the question still proposed and in its `depends:`) with that `act:`. Rejecting the question
    (`reject` or `review -i`) takes it out of the retried task's `depends:` with a Notes line, so
    the retry runs at the next dispatch; any other task that depends on a dropped one is left as it
    is. **replan:** a checked human TASK block is filed as a proposed task. A missing or refused block files a fallback task. The blocked task depends on it.
    **close:** a suggestion only, for a block where closing the task is the whole answer. It files no
    task, adds no dependency and leaves the task `blocked`. The Notes line and the row (`as`,
    `evidence`) carry it, and a human decides. If dispatch already filed a human task for the same
    block and it is still `proposed`, the suggestion names it (`human`) and the `ergon reject` command
    that drops it. While the suggestion holds, `ergon set <ID> status=ready` and `status=doing` are
    refused in an agent shell; a human can still run either one. A new block ends the suggestion.
    **Once only:** a task that blocks again for the same reason (the block's reason cut to its kind:
    a red gate's layer, a reason's head before its first `: `, or its first 80 characters, with
    paths and numbers blanked) after a retry gets no fix, retry or replan, whatever NEXT says. The
    Notes line says it waits for a human. A close is still suggested, as it moves nothing. Retries are also capped at one per approval, whatever the
    reason, so a worker's reworded reason can't earn a second: once a retry has moved the task to
    ready since its last `approved` row, a `NEXT: retry` is refused (`retry refused — it was already
    retried once since its approval …`) and the task waits for a human; a new approval earns one
    more. No step changes the task's tier, `touches:` or `accept:`, nor its brief. A retry changes
    its status, and a fix or replan adds to its `depends:`. A reply with no DIAGNOSIS line, output
    that isn't JSON, an error or a changed checkout writes nothing, records a `diagnose_failed` row,
    exits 1 and leaves the block to diagnose again. It refuses a task that isn't `blocked`, one
    parked by the usage limit (`limited:`) or on a worker's question (`asking:`, which a human's
    `ergon answer` settles), one with no `blocked` row (blocked by hand), and a block that already
    has a `diagnosed` row: the next block can be diagnosed once the task blocks again. Logs go in
    `<state>/runs/diagnose/`. **From dispatch:** with `diagnose = true` in `.ergon/config.toml` (the
    default; `false` turns it off), each dispatch scan runs this on every blocked task whose newest
    block has no `diagnosed` row (this run's blocks and earlier runs' alike), except a usage-limit
    park, a question or a block a second Ctrl-C left, each in a `--jobs` slot. Its cost counts in
    `spent()`, `--budget-total`, `budget_cap` and the status file's `spend.diagnose`; a spent cap or
    a usage-limit pause holds it until a scan that can run it, and a failed run is tried again by
    the next dispatch, not the next scan. A retry relaunches the task in the same run (T-325). With
    it on, a worker's `RESULT: blocked` files no human task: the diagnosis's replan does
    (`file_human` stays for `diagnose = false`); a red gate on the base still files its gate fix.
    `--dry-run` lists `would run  diagnose T-NNN`.

    **Release:** each dispatch scan checks blocked tasks before it selects tasks to launch.
    `ergon set`, `ergon close --as done` and `ergon accept` check after they finish a task.
    `ergon approve` checks after it approves a blocked task again. Each command prints the releases.
    All dependencies must be done, and at least one must have become done after the newest block.
    A question, a usage-limit park, an open close suggestion or a `base_red` row prevents release.
    The task must pass the retry approval and brief checks. A dropped dependency prevents release.
    Release writes one `status` row and one Notes line naming the done dependencies. It leaves the
    retry count as it was, and the task can launch in the same run. A refused release writes nothing.
    In shared mode, the local history row must identify the current block on the state branch.
    A synced completion counts if its state commit descends from the block's commit.
    A block with no recorded state parent needs a human to release it in shared mode.
  - **Blocked, in review.** `ergon review` has a BLOCKED section: each blocked task that isn't
    `asking` or `limited`, one line each for its newest block's `diagnosis:`, the `next:` step filed
    for it and the `act:` command. The step reads `fix T-NNN (<its status now>)`, `re-plan T-NNN
    (<status>)`, `retried at HH:MM`, `close suggested as done: <evidence>` (or `as dropped`), or
    `waits for you (<why>)` (a repeated block, a refused retry,
    a cycle, no NEXT); act is `ergon approve T-NNN` for a proposed fix or re-plan, `ergon dispatch`
    for a ready one or a retry, the full `ergon close <ID> --as … --reason …` command for a close
    (the evidence is model output, so it is quoted for the shell), else `ergon show <ID>` then `ergon set <ID> status=ready` or `ergon
    close`. A block with no `diagnosed` row says `diagnosis pending`, `diagnose = false` (when
    `.ergon/config.toml` sets it) or `diagnosis failed: <reason>`, with the block's log path, and act
    `ergon diagnose <ID>`. Only rows naming the newest `blocked` row's `at` count. The board's
    BLOCKED group and `/t/T-NNN` (a Blocked section) show the same lines, escaped, the filed task
    linked; the full text stays in Notes. `ergon review -i` walks the tasks with a close suggestion.
    It offers close as done (`d`), close as dropped (`x`), retry (`r`), skip and quit. The evidence is
    the default reason. A close takes the same path as `ergon close`, with one confirmation and one
    signature. A retry is the same move as `ergon set <ID> status=ready`.

## An epic's conflict with the trunk

From "One branch per epic" in `SKILL.md`:

- **A conflict with the trunk, resolved by an agent.** `ergon finish E-00N --resolve [--budget PCT]
  [--timeout MIN]` hands the conflict to a resolver: one agent call in the epic's
  worktree (`start`'s, made if there is none) on `epic/<name>`, run outside the state lock. Its
  prompt names the trunk, the conflicted files, the trunk's commits since the fork (`git log
  --oneline <fork>..<trunk>`), the epic's Goal and Constraints and each done task's title, so it
  knows what each side meant. **Its contract** is a conflict round's (see Dispatch, **Conflict
  rounds**): `git merge <trunk>`, resolve only the conflicted hunks, commit the merge citing the
  epic ID, nothing else; it ends `RESULT: done` or `RESULT: blocked — <why>` (no one answers
  questions there). **The checks:** the worktree is clean, the tip is a merge commit with the
  trunk's tip as a parent whose message cites `E-00N`, no `<<<<<<< ` / `>>>>>>> ` line is left in a
  file the branch changes, the branch now merges cleanly, the weakening check finds nothing the
  merge itself adds beyond both sides (a gate file that differs from both parents, so a conflicted
  gate file is yours to merge, or an added line in neither parent matching a `[gates] suppress`
  marker; a `verify` row with `layer: "weaken"` records a veto), and then the trunk's gates
  (`[gates]` static and runtime, or `verify`) run in that worktree. Any miss (or a block, a
  question, a red gate) merges nothing: the epic branch is put back where it was (the message gives
  the attempt's commit, to bring it back by hand), the epic stays open, and `finish` prints why and
  exits non-zero. On a pass, the usual finish runs under the lock, so the trunk's history has the
  resolution commit and then `Merge E-00N: <title>`. With no conflict it just finishes. Without
  `--resolve`, `finish` is unchanged; its conflict message suggests `--resolve`.
- **A clean merge into a moved trunk is gated (T-435).** `finish_epic` refuses a clean merge when
  gates are set and the trunk has commits the epic branch lacks: git only catches overlapping hunks,
  so a rename plus a new caller merges cleanly and breaks. `ergon finish E-00N` (and dispatch's
  auto-finish, and `--resolve` after its resolver) first merges the trunk into `epic/<name>` in the
  epic's worktree (a commit citing the epic) and runs the trunk's gates there, outside the lock; a
  pass leaves a `verify` row with `merged: true`, and the finish then lands as usual. A red puts the
  branch back where it was and stops with the gate output, nothing merges. With `--resolve`, or in
  dispatch with `conflict_rounds` above 0, a red first goes to a fix worker in the epic's worktree for up to `conflict_rounds`
  rounds, its fix checked by the weakening check and the gates rerun. A trunk that hasn't moved
  lands with no extra gate run, and with no gates set nothing changes.
- **In dispatch**, when a task's landing completes its epic and the epic's branch conflicts with the
  trunk, the same resolver runs once (outside the lock, after the task's own landing) when
  `conflict_rounds` is above 0, its call capped at `--budget` and counted in the task's cost toward
  `--budget-total` (it doesn't start if it would cross the cap, as for a conflict round). Then the
  epic finishes under the lock. With `conflict_rounds = 0`, or when it fails, dispatch prints `E-00N
  is complete but not merged: <why>`, with the `--resolve` hint, and the epic stays open. A
  resolver's log is `<state>/runs/resolve/E-00N-<time>.json`. History: a `conflict` row (`task`
  null, the epic set), a `worker_end` row for the resolver (`tier: opus`, `after: "conflict"`), a
  `verify` row per gate, then `epic_finished` as usual.
- **What the epic resolver is shown** of the trunk side: the same list of tasks that landed on the
  trunk since the epic's fork (title, What, Done when, quoted, capped), beside the epic's own brief
  and tasks; it must keep each listed Done when true.

A replan supplies one human TASK block with a Commands section. Missing or refused blocks file a fallback task.

Ergon runs a human task's Commands block only in approve, after `y`.
Then the read-only `task-verify` agent checks the work.
This check sits outside the layers above.
It writes a `review` row with `kind: human-command`, and the reviewer statistics skip that row.
A failed verification is not a worker round.
It writes a Note and leaves the task ready.
The next approve verifies again and skips the block.
