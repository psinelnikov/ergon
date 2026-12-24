"""An epic's conflict with the trunk: a resolver merges the trunk in."""
import re
import subprocess
import time

from . import config as _config
from . import runner as _runner
from . import conflicts as _conflicts
from . import gitops as _gitops
from . import history as _history
from . import policies as _policies
from . import prompts as _prompts
from . import tasks as _tasks
from . import weakening as _weakening
from . import worker as _worker


# ---------- an epic's conflict with the trunk ----------
# When an epic's last task lands but its branch conflicts with the trunk (finish_epic raises
# ConflictError), a resolver merges the trunk in, in the epic's worktree: one `claude -p --agent
# task-hard`, outside the state lock, with the conflict round's contract and checks
# (conflict_checks), plus a merge commit that cites the epic. Then the trunk's gates run in that
# worktree. A miss puts the epic branch back where it was, so nothing changes; a pass leaves
# finish_epic to merge it as usual, under the lock. `ergon finish E-NNN --resolve` runs it, and
# so does dispatch, once, when conflict_rounds is above 0. No one resumes a resolver: there's no
# task to park, so a question or a block only says why nothing merged.

EPIC_AGENT_TIER = "hard"

EPIC_CONFLICT_RULES = """
Resolve only the conflicted hunks, so that both sides' intent survives: the commits above, and the
tasks listed with them (where there are any), say what the trunk side meant, and the epic's brief and
tasks below say what the epic's side meant. Keep each listed trunk task's Done when true after the
merge. Don't
rebase, reset or force-move the branch, and change nothing else. When you finish, ergon checks: the
worktree is clean, the tip of {branch} is a merge commit with {main}'s tip as a parent and a message
citing {id}, no conflict marker lines (`<<<<<<< ` or `>>>>>>> ` at the start of a line) are left in
the files the branch changes, {branch} now merges cleanly into {main}, and the merge changes no gate
file that differs from both sides and adds no suppression marker. Then the trunk's gates run in
this worktree. A miss puts {branch} back where it was, and nothing merges.
"""

EPIC_CONFLICT_PROMPT = """You are resolving a merge conflict for epic {id}, {title}. Every task of the epic is done, but
the work on {id} conflicts with its base, the trunk {main}, which moved since the epic started, so
{branch} can't merge into {main}. You work in the epic's worktree, {wt}, on {branch}.

{body}
What the epic's side meant, from its brief:

## Goal
{goal}

## Constraints
{constraints}

Its done tasks, whose commits are on {branch}:
{tasks}
{rules}
No one answers questions in this run. If you can't reconcile the two sides, don't guess: end with
`RESULT: blocked — <why>`, and a human merges it by hand. Otherwise end with `RESULT: done` once the
merge is committed.
"""


def resolve_dir():
    return _config.RUNS / "resolve"


def epic_resolver_prompt(e, tasks, found, wt, branch):
    kids = sorted((t for t in tasks.values() if t.get("epic") == e["id"] and t["status"] == "done"),
                  key=lambda t: t["id"])
    rules = _worker.worker_rules()
    pol = _policies.policies_text()
    fmt = dict(id=e["id"], branch=branch, main=_config.MAIN)
    return EPIC_CONFLICT_PROMPT.format(
        **fmt, title=e["title"], wt=wt,
        body=_conflicts.conflict_body(e, found, branch, rules=EPIC_CONFLICT_RULES.format(**fmt)),
        goal=_gitops.epic_section(e, "Goal") or "(none)",
        constraints=_gitops.epic_section(e, "Constraints") or "(none)",
        tasks="\n".join(f"- {t['id']} {t['title']}" for t in kids) or "(none)",
        rules=(f"\nThis project's worker rules:\n\n{rules}\n" if rules else "")
        + (_prompts.WORKER_POLICIES.format(policies=pol) if pol else ""))


def put_back(wt, branch, old):
    """Return the epic branch to `old` (its tip before the resolver ran), dropping whatever the
    resolver left in the worktree: it was clean when the resolver started. Returns what happened."""
    new = _gitops.tip(branch)
    if _gitops.merging(wt):
        subprocess.run(["git", "-C", str(wt), "merge", "--abort"], capture_output=True)
    try:
        if _gitops.git("branch", "--show-current", cwd=wt) == branch:
            _gitops.git("reset", "-q", "--hard", old, cwd=wt)
        else:
            _gitops.git("update-ref", f"refs/heads/{branch}", old)
    except _gitops.GitError as err:
        return f"couldn't put {branch} back at {old[:12]}: {err}"
    if new and new != old:
        return (f"{branch} is back at {old[:12]}; the resolver's attempt was {new[:12]} "
                f"(`git -C {wt} reset --hard {new[:12]}` brings it back)")
    return f"{branch} is unchanged"


def resolution_weakening(old, trunk, branch):
    """The weakening check on a resolver's merge alone: [] or one finding per file. Only what the
    merge adds beyond both sides counts (a file that differs from both parents, `old`, the epic's
    tip before, and `trunk`, the trunk's tip it merged): any gate file so (a conflicted gate file is
    a human's to merge), and an added line in neither parent matching a suppression marker. The
    tasks' own changes were checked when each landed."""
    def changed(a):
        return set(p for p in _gitops.git("diff", "--name-only", "-z", "--no-renames", a, branch, raw=True).split("\0") if p)
    found = []
    for path in sorted(changed(old) & changed(trunk)):
        pattern = _weakening.gate_file_hit(path)
        if pattern:
            found.append(f"{path} changed in the merge (a gate file: protect `{pattern}`)")
            continue
        new = set(_weakening.added_lines(f"{old}..{branch}", path)) & set(_weakening.added_lines(f"{trunk}..{branch}", path))
        hit = next(((rx, l) for l in sorted(new) for rx in _config.SUPPRESS if rx.search(l)), None)
        if hit:
            found.append(f"{path} gets a suppression marker in the merge (suppress `{hit[0].pattern}`): "
                         f"`{hit[1].strip()[:120]}`")
    return found


def resolve_epic(e, args, info=None):
    """If epic e's branch conflicts with the trunk, run the resolver in its worktree and check its
    merge, then the trunk's gates. Outside the state lock. Returns (ok, what happened); on a miss
    the branch is put back (put_back). `info`, when given, gets the call's cost added. Never
    raises GitError."""
    eid, branch, info = e["id"], _gitops.epic_branch(e), info if info is not None else {}
    try:
        if not _gitops.branch_exists(branch) or _gitops.merge_tree(_config.MAIN, branch)[0] is not None:
            return True, f"{branch} merges cleanly into {_config.MAIN}: nothing to resolve"
        wt = _gitops.open_epic(e)
        if _gitops.merging(wt) or _gitops.dirty_paths(wt):
            return False, f"uncommitted changes in {wt}: commit or clear them, then run `ergon finish {eid} --resolve`"
        if _gitops.git("branch", "--show-current", cwd=wt) != branch:
            return False, f"{wt} isn't on {branch}"
        old = _gitops.git("rev-parse", branch)
        found = _conflicts.find_conflicts(_config.MAIN, wt, branch, [])
    except _gitops.GitError as err:
        return False, str(err)
    if not found:  # the trunk moved meanwhile and no longer conflicts
        return True, f"{branch} merges cleanly into {_config.MAIN}: nothing to resolve"
    what = "; ".join(s["reason"] for s in found)
    for s in found:
        _history.record("conflict", e, files=s["files"], base=s["base"], round=1, companion=None)
    prompt = epic_resolver_prompt(e, _tasks.load(_config.ITEMS), found, wt, branch)
    print(f"  conflict {eid}  {branch} {what}: a resolver ({EPIC_AGENT_TIER}) merges {_config.MAIN} in {wt}",
          flush=True)
    start = time.monotonic()
    tt = dict(e, tier=EPIC_AGENT_TIER)
    try:
        verdict, why, finfo = _worker._run_worker(tt, wt, args, _worker.worker_agents(), _worker.worker_settings(), prompt,
                                                  logs=resolve_dir(), kind="resolve")
    except KeyboardInterrupt:  # `finish --resolve` in a terminal (dispatch's own SIGINT handler never raises this)
        _runner.kill_workers()  # the resolver runs in its own session, so the Ctrl-C didn't reach it
        raise SystemExit(f"{eid} not merged: interrupted. {put_back(wt, branch, old)}")
    seconds = round(time.monotonic() - start, 1)
    _history.record("worker_end", e, tier=EPIC_AGENT_TIER, verdict=verdict, reason=why, session=finfo.get("session"),
                    cost=finfo.get("cost"), seconds=seconds, log=finfo.get("log"), after="conflict",
                    cli=finfo.get("cli"), model=finfo.get("model"))
    info["cost"] = info.get("cost", 0) + finfo.get("cost", 0)
    info.update(offline=finfo.get("offline"), limited=finfo.get("limited"))
    failed = None
    if verdict == "asking":
        failed = "the resolver asked instead of merging: " + "; ".join(q for q, _ in finfo.get("questions") or [])
    elif verdict != "done":
        failed = f"the resolver ended {verdict}: {why}"
    else:
        try:
            failed = _conflicts.conflict_checks(found, branch)
            if not failed and not re.search(rf"\b{re.escape(eid)}\b", _gitops.git("log", "-1", "--format=%B", branch)):
                failed = f"the merge commit at the tip of {branch} doesn't cite {eid}"
            if not failed:  # the merge's trunk parent: the tip it was given, or a later one (conflict_checks)
                parents = _gitops.git("rev-list", "--parents", "-n", "1", branch).split()[1:]
                trunk = next((x for x in parents if x != old and _gitops.is_ancestor(x, _config.MAIN)), found[0]["tip"])
            weak = [] if failed else resolution_weakening(old, trunk, branch)
            if weak:
                failed = "the weakening check vetoed the merge: " + "; ".join(weak[:_weakening.WEAKEN_MAX]) + (
                    f"; and {len(weak) - _weakening.WEAKEN_MAX} more" if len(weak) > _weakening.WEAKEN_MAX else "")
                _history.record("verify", e, ok=False, cmd="weakening check", layer="weaken", seconds=0,
                                log=None, findings=weak)
        except _gitops.GitError as err:
            failed = str(err)
        try:
            for layer, cmd in ([] if failed else _worker.gate_cmds({})):  # the trunk's gates: an epic has no verify: of its own
                failed = _weakening._run_gate(e, wt, layer, cmd, None)
                if failed:
                    break
        except _runner.Killed as err:  # no verdict: the merge stops
            failed = str(err)
        except KeyboardInterrupt:  # put back too: a later finish would take the merge as one the gates passed
            raise SystemExit(f"{eid} not merged: interrupted. {put_back(wt, branch, old)}")
    if failed:
        return False, f"{failed} (log {finfo.get('log')}). {put_back(wt, branch, old)}"
    return True, f"the resolver merged {_config.MAIN} into {branch} ({what}) and the gates passed"


EPIC_GATE_PROMPT = """You are fixing a red gate on the merge for epic {id}, {title}. Every task of the epic
is done and {branch} merges cleanly into the trunk {main}, which moved since the epic started. ergon
merged {main} into {branch} in your worktree, {wt}, and the trunk's gates failed on that merge:

{failure}

Two sides that merge cleanly can still break each other (a rename and a new caller, two definitions of
one name). Fix the combination in this worktree, on {branch}, and commit it with a message citing
{id}. Change only what the failure needs, edit no gate file, add no suppression marker, and don't
rebase, reset or force-move the branch. ergon runs the gates again on your commit. No one answers
questions in this run: if you can't fix it, end with `RESULT: blocked - <why>`. Otherwise end with
`RESULT: done` once the fix is committed.

The epic's Goal:
{goal}
{rules}"""


def gate_epic(e, args, info=None, agent=False):
    """T-435: a complete epic whose branch merges cleanly into a trunk that moved: merge the trunk into
    the epic's branch in its worktree and run the trunk's gates there, outside the state lock, so
    finish_epic only ever lands a merge the gates saw. Nothing to do (True) when no gates are set, the
    trunk hasn't moved, the branch has nothing to merge, or the merge conflicts (the resolver's case).
    A red goes to a fix worker in the worktree, up to conflict_rounds times, when `agent`; then the
    branch is put back (put_back) and (False, why) names the gate output. Never raises GitError."""
    eid, branch, info = e["id"], _gitops.epic_branch(e), info if info is not None else {}
    try:
        if not _gitops.trunk_gates_set() or not _gitops.branch_exists(branch):
            return True, ""
        if (_gitops.is_ancestor(_config.MAIN, branch) or _gitops.is_ancestor(branch, _config.MAIN)
                or _gitops.merge_tree(_config.MAIN, branch)[0] is None):
            return True, ""
        wt = _gitops.open_epic(e)
        if _gitops.merging(wt) or _gitops.dirty_paths(wt) or _gitops.git("branch", "--show-current", cwd=wt) != branch:
            return True, ""  # finish_epic says why it can't merge
        old, trunk = _gitops.git("rev-parse", branch), _gitops.tip(_config.MAIN)
        _gitops.git("merge", "--no-edit", "-m", f"Merge {_config.MAIN} into {branch} ({eid})", trunk, cwd=wt)
    except _gitops.GitError as err:
        return False, str(err)
    print(f"  merging  {eid}  {_config.MAIN} moved since {branch} branched: merged it in {wt}, running the gates",
          flush=True)
    rounds = _config.CONFLICT_ROUNDS if agent else 0
    for n in range(rounds + 1):
        failed = None
        try:
            for layer, cmd in _worker.gate_cmds({}):  # the trunk's gates: an epic has no verify: of its own
                failed = _weakening._run_gate(e, wt, layer, cmd, n + 1, merged=True)
                if failed:
                    break
        except _runner.Killed as err:  # no verdict: the merge stops, with no fix worker
            failed = str(err)
            break
        except KeyboardInterrupt:  # put back too: a later finish would take the merge as one the gates passed
            raise SystemExit(f"{eid} not merged: interrupted. {put_back(wt, branch, old)}")
        if not failed:
            return True, f"{_config.MAIN} merged into {branch} and the gates passed"
        if n == rounds:
            break
        tt = dict(e, tier=EPIC_AGENT_TIER)
        rules = _worker.worker_rules()
        prompt = EPIC_GATE_PROMPT.format(
            id=eid, title=e["title"], branch=branch, main=_config.MAIN, wt=wt, failure=failed,
            goal=_gitops.epic_section(e, "Goal") or "(none)",
            rules=f"\nThis project's worker rules:\n\n{rules}\n" if rules else "")
        print(f"  fixing   {eid}  gates red on the merge, round {n + 1} of {rounds}: a worker ({EPIC_AGENT_TIER}) in {wt}",
              flush=True)
        start = time.monotonic()
        try:
            verdict, why, finfo = _worker._run_worker(tt, wt, args, _worker.worker_agents(), _worker.worker_settings(), prompt,
                                                      logs=resolve_dir(), kind="fix")
        except KeyboardInterrupt:
            _runner.kill_workers()
            raise SystemExit(f"{eid} not merged: interrupted. {put_back(wt, branch, old)}")
        except Exception as err:  # noqa: BLE001
            return False, f"the fix worker crashed: {err}. {put_back(wt, branch, old)}"
        _history.record("worker_end", e, tier=EPIC_AGENT_TIER, verdict=verdict, reason=why, session=finfo.get("session"),
                        cost=finfo.get("cost", 0), seconds=round(time.monotonic() - start, 1), log=finfo.get("log"),
                        after="gate")
        info["cost"] = info.get("cost", 0) + finfo.get("cost", 0)
        info.update(offline=finfo.get("offline"), limited=finfo.get("limited"))
        if verdict != "done":
            failed = f"the fix worker ended {verdict}: {why}; the gates were red: {failed}"
            break
        try:
            if _gitops.merging(wt) or _gitops.dirty_paths(wt):
                failed = f"the fix worker left uncommitted changes in {wt}; the gates were red: {failed}"
                break
            weak = resolution_weakening(old, trunk, branch)
        except _gitops.GitError as err:
            failed = str(err)
            break
        if weak:
            failed = "the weakening check vetoed the fix: " + "; ".join(weak[:_weakening.WEAKEN_MAX])
            break
    return False, f"{failed}. {put_back(wt, branch, old)}"


def finish_resolve(args):
    """`ergon finish E-NNN [--resolve]`: with --resolve the resolver, then (always) the gates on the
    trunk's merge when it moved (gate_epic; fix rounds only with --resolve), outside the state lock,
    then finish_epic under it."""
    e = _tasks.load(_config.EPICS).get(args.id)
    if not e:
        raise SystemExit(f"no such epic: {args.id}")
    if not _gitops.epic_complete(args.id, _tasks.load(_config.ITEMS)):
        raise SystemExit(f"{args.id} still has open tasks")
    resolve = bool(getattr(args, "resolve", False))
    args.permission_mode = getattr(args, "permission_mode", None) or "auto"
    if resolve:
        ok, why = resolve_epic(e, args)
        if not ok:
            raise SystemExit(f"{args.id} not merged: {why}")
        print(f"  {why}", flush=True)
    ok, why = gate_epic(e, args, agent=resolve)
    if not ok:
        raise SystemExit(f"{args.id} not merged: {why}")
    with _gitops.state_lock():
        try:
            _gitops.finish_epic(args.id)
        except _gitops.GitError as err:
            raise SystemExit(str(err))
