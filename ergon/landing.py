"""A base that moved: merging it into the branch, rerunning the gates, and landing."""
import re
import subprocess
import threading
from pathlib import Path

from . import config as _config
from . import conflicts as _conflicts
from . import fix_rounds as _fix_rounds
from . import gitops as _gitops
from . import history as _history
from . import nested as _nested
from . import tasks as _tasks
from . import weakening as _weakening
from . import worker as _worker


# ---------- a base that moved ----------
# The gates run on task/<ID> as it was cut. If the base moved since and merges cleanly, landing
# would put a tree on the base that no gate has seen. So dispatch (and accept) merges each moved
# base into the branch itself, in the task's worktree, with no worker, and reruns the done checks,
# the weakening check and the gates on the merge, outside the state lock (T-196). A red goes to a
# verify fix round (fix_loop, sharing verify_rounds); review reruns only after a fix round, since
# the merge adds no code of the worker's. Under the lock, a base that moved again since sends the
# task back out for another pass, up to remerge_rounds; then it blocks, the base kept moving.
# Tasks of one run that land on a common branch take those passes in line (LandingLine, T-209),
# one at a time, those that made more passes first, so waiting for the others costs no pass.


class LandingLine:
    """The order a dispatch run's finished tasks land in (T-209). Side by side, six tasks green at
    once each ran a pass on their merge, each landing sent the rest out for another, and the sixth
    needed five passes, past remerge_rounds. In line, of the tasks landing on a common branch (the
    base, a companion's trunk), one at a time merges its moved base in, runs the gates on the merge
    and lands; the rest wait their turn, which uses up no pass. Next up: the one that made the most
    passes (info["remerges"]), then the one in line first. A task steps out while a worker of its
    runs (a conflict or fix round), keeping its place, so the line never waits on a worker. Within
    one run only: another dispatch, or `accept`, can still move the base, and remerge_rounds bounds
    that."""

    def __init__(self):
        self.cond = threading.Condition()
        self.members = {}  # task id -> {"targets", "info", "going"}: in line now; going: its turn
        self.places = {}  # task id -> when it first joined, kept while it steps out
        self.joined = 0

    def rank(self, tid):
        return (-(self.members[tid]["info"].get("remerges") or 0), self.places[tid])

    def blocker(self, tid):
        """Holding cond: the task tid waits for, or None. One sharing a branch with it whose turn it
        is, else the first of those ranked ahead of it."""
        me = self.members[tid]
        others = [o for o, m in self.members.items() if o != tid and m["targets"] & me["targets"]]
        going = [o for o in others if self.members[o]["going"]]
        ahead = sorted((o for o in others if self.rank(o) < self.rank(tid)), key=self.rank)
        return (going or ahead or [None])[0]

    def wait(self, tid, targets, info, say=None):
        """Join the line (or rejoin it, in the same place) and return when it's tid's turn: at once
        if it already is. say(other) is called once, if it waits."""
        with self.cond:
            if self.members.get(tid, {}).get("going"):
                return
            if tid not in self.places:
                self.places[tid], self.joined = self.joined, self.joined + 1
            self.members[tid] = {"targets": frozenset(targets), "info": info, "going": False}
            told = False
            while True:
                other = self.blocker(tid)
                if other is None:
                    self.members[tid]["going"] = True
                    return
                if say and not told:
                    say(other)
                    told = True
                self.cond.wait()

    def step_out(self, tid):
        """tid leaves the line for now (a worker of its runs), keeping its place."""
        with self.cond:
            if self.members.pop(tid, None) is not None:
                self.cond.notify_all()

    def leave(self, tid):
        """tid is through: landed, blocked, parked or held for review."""
        with self.cond:
            self.members.pop(tid, None)
            self.places.pop(tid, None)
            self.cond.notify_all()


def landing_targets(base, pubs):
    """The branches a task lands on: its base, and each companion's trunk it touches."""
    return {(None, base)} | {(c["name"], c["trunk"]) for c, _ in pubs}

def moved_bases(base, wt, branch, pubs):
    """Where the base's tip isn't an ancestor of the task branch, companions first (land()'s order),
    each a dict: c (the companion, or None), base, repo, tree (the task's worktree there), tip (the
    base's), fork, log (`git log --oneline fork..tip`), clean (it merges without a conflict) and
    files (the conflicted ones). Raises GitError."""
    spots = [(c, c["trunk"], c["path"], pub) for c, pub in pubs] + [(None, base, None, wt)]
    out = []
    for c, b, repo, tree in spots:
        tip = _gitops.git("rev-parse", b, cwd=repo)
        if _gitops.is_ancestor(tip, branch, repo):
            continue
        merged, files = _gitops.merge_tree(tip, branch, repo)
        if merged is None and not c:  # gitlinks the pass bumps before it merges this in (merge_base_in)
            files = sorted(set(files) - _nested.bumpable(tip, files, pubs))
        fork = _gitops.git("merge-base", tip, branch, cwd=repo)
        out.append({"c": c, "base": b, "repo": repo, "tree": tree, "tip": tip, "fork": fork, "parent": wt,
                    "log": _gitops.git("log", "--oneline", f"{fork}..{tip}", cwd=repo),
                    "clean": merged is not None or not files, "files": files})
    return out


def bases_text(moved):
    return " and ".join(f"{s['c']['name'] + ' ' if s['c'] else ''}{s['base']}" for s in moved)


def merge_base_in(t, s, branch, n, by):
    """Merge the moved base `s` (moved_bases') at the tip it recorded into the branch, in the
    task's worktree there: `git merge --no-edit -m "Merge <base> into task/<ID> (<ID>)"`, with no
    ID in a companion with forbid_tracker_ids. Sets s["commit"] and records a `merged_base` row
    (`round` is the pass, n). A nested repo's merge bumps its gitlink in the parent's worktree
    (s["parent"]) right after. Raises GitError, the merge aborted."""
    c, tree = s["c"], str(s["tree"])
    msg = f"Merge {s['base']}" if c and c["forbid_ids"] else f"Merge {s['base']} into {branch} ({t['id']})"
    r = subprocess.run(["git", "-C", tree, "merge", "--no-edit", "-m", msg, s["tip"]], capture_output=True, text=True)
    if r.returncode:
        subprocess.run(["git", "-C", tree, "merge", "--abort"], capture_output=True)
        raise _gitops.GitError(f"merging {bases_text([s])} into {branch} in {tree} failed: "
                               f"{(r.stderr or r.stdout).strip()[:300]}")
    s["commit"] = _gitops.git("rev-parse", "HEAD", cwd=tree)
    _history.record("merged_base", t, base=s["base"], tip=s["tip"], fork=s["fork"], branch=branch,
                    companion=c["name"] if c else None, commit=s["commit"], round=n, by=by)
    if c and c["gitlink"]:  # the nested tip moved: the parent's gitlink follows before its own merge and the gates
        _nested.bump_gitlink(t, s["parent"], branch, c, by)


def branch_heads(moved):
    """The task branch's tip in each worktree a pass on `moved` writes to, before it merges."""
    trees = {str(s["tree"]) for s in moved} | {str(s["parent"]) for s in moved}
    return {tree: _gitops.git("rev-parse", "HEAD", cwd=tree) for tree in trees}


def restore_heads(heads):
    """Put each worktree back on the tip branch_heads() recorded, merge and bumps undone. Invariant:
    a branch that holds a merge of its base has had the gates run on it, or the merge is not there.
    Else the next accept sees no moved base and lands the merge with no gate run. Never raises."""
    for tree, head in heads.items():
        subprocess.run(["git", "-C", tree, "merge", "--abort"], capture_output=True)
        subprocess.run(["git", "-C", tree, "reset", "--hard", "-q", head], capture_output=True)


def merged_gates(t, base, wt, branch, pubs, rnd=None, tier=None):
    """The pass on a merge with a moved base: the done checks, the weakening check and the gates
    (run_verify), their rows marked `merged: true`. Returns (failure or None, fixable: "weaken",
    "verify" or False). Raises GitError."""
    failed = _fix_rounds.done_checks(t, base, wt, branch, pubs)
    if failed:
        return failed, False
    failed = _weakening.run_weakening(t, base, branch, pubs, rnd, tier, merged=True)
    if failed:
        return failed, "weaken"
    failed = _weakening.run_verify(t, wt, rnd, merged=True)
    if failed:
        if "(runtime gate)" in failed:
            log = re.search(r"\(full output (\S+?)\)\s*$", failed)
            _weakening.save_incident(t, "runtime", failed, base, branch, pubs, log=log and log[1], tier=tier)
        return failed, "verify"
    return None, False


MERGED_RED = """Your branch was green alone, and went red merged with its base: {bases} moved since you
started, so dispatch merged {it} into {branch} and ran the gates on the merge. What came in:

{body}
Make your work fit those changes, on {branch} on top of the merge: don't revert or redo the merge,
and don't undo the base's commits.
"""


def merged_text(t, moved, branch):
    """The fix round's lines on a red merge: per merged base its tip, dispatch's merge commit and
    the base's commits since the fork (`git log --oneline <fork>..<base>`)."""
    parts = []
    for s in moved:
        lines = s["log"].splitlines()
        shown = "\n".join("    " + l for l in lines[:_conflicts.CONFLICT_LOG_MAX]) + (
            f"\n    ... and {len(lines) - _conflicts.CONFLICT_LOG_MAX} more" if len(lines) > _conflicts.CONFLICT_LOG_MAX else "")
        where = f"{s['c']['name']}, in its worktree" if s["c"] else "This repo, in"
        parts.append(f"- {where} {s['tree']}: {s['base']} (at {s['tip'][:12]}), merged in by "
                     f"{(s.get('commit') or '?')[:12]}. {s['base']}'s commits since {branch} forked from it, "
                     f"`git -C {s['tree']} log --oneline {s['fork'][:12]}..{s['base']}`:\n{shown or '    (none)'}")
    return MERGED_RED.format(bases=bases_text(moved), it="them" if len(moved) > 1 else "it", branch=branch,
                             body="\n".join(parts))


def moving_note(moved, passes):
    """Why a task whose base moved (again) gets no more passes."""
    where = bases_text(moved)
    if not _config.REMERGE_ROUNDS:
        return (f"{where} moved since the branch was cut, and remerge_rounds = 0 lets no pass run the gates "
                "on its merge")
    return (f"the base kept moving: {where} moved again after {passes} pass(es) merging it in and running "
            f"the gates (remerge_rounds = {_config.REMERGE_ROUNDS})")


def merged_rows(t):
    """The merges of the last pass recorded for t (its latest `merged_base` rows of one round and
    one `by`), as dicts: base, tip, fork, companion, commit."""
    rows = [r for r in _history.read() if r.get("task") == t["id"] and r.get("event") == "merged_base"]
    if not rows:
        return []
    last = rows[-1]
    out = []
    for r in reversed(rows):
        if (r.get("round"), r.get("by")) != (last.get("round"), last.get("by")):
            break
        out.insert(0, r)
    return out


def merged_refound(t, wt, pubs):
    """moved_bases()'s dicts for the merges of t's last pass (merged_rows), rebuilt on this
    dispatch's worktrees, with their commits; [] when none applies. Raises GitError."""
    comps = {c["name"]: (c, pub) for c, pub in pubs}
    out = []
    for r in merged_rows(t):
        name = r.get("companion")
        if name and name not in comps:
            continue
        c, tree = comps[name] if name else (None, wt)
        repo = c["path"] if c else None
        out.append({"c": c, "base": r["base"], "repo": repo, "tree": tree, "tip": r["tip"], "fork": r["fork"],
                    "commit": r.get("commit"), "clean": True, "files": [], "parent": wt,
                    "log": _gitops.git("log", "--oneline", f"{r['fork']}..{r['tip']}", cwd=repo)})
    return out


def land(t, base, wt, branch, pubs=(), accepted=None):
    """After gate() passes: merge (companions first), clean up. Returns (verdict, reason).
    Nothing merges unless every merge would go through cleanly. Caller holds the state lock.
    `accepted` ("<name> <date>", from `accept`) forces a merge commit into base that records
    who accepted it: task files are local, so history is the only lasting record."""
    kept = _conflicts.kept_note(wt, branch, pubs)
    for c, pub in pubs:
        try:
            failed = _nested.gitlink_problem(t, base, branch, c) if c["gitlink"] else None
        except _gitops.GitError as err:
            failed = str(err)
        if failed:
            return "blocked", f"{failed}. {kept}"
        if c["forbid_ids"]:
            leak = _config.TRACKER_ID.search(_gitops.git("log", "--format=%B", f"{c['trunk']}..{branch}", raw=True, cwd=c["path"]))
            if leak:
                return "blocked", (f"a {c['name']} commit on {branch} cites {leak.group()}; tracker IDs stay out "
                                   f"of {c['name']}, so reword it in {pub}. {kept}")
        try:
            _gitops.merge_check(c["trunk"], branch, c["path"])
        except _gitops.GitError as err:
            return "blocked", f"{c['name']}: {err}. {kept}: merge by hand"
    if pubs:
        try:
            _gitops.merge_check(base, branch)
        except _gitops.GitError as err:
            return "blocked", f"{err}. {kept}: merge by hand"
    landed, tips = [], []
    for c, pub in pubs:
        # A fast-forward writes no message at all; a merge commit cites no tracker ID if forbidden.
        msg = f"Merge {_config.TRACKER_ID.sub('', t['title']).strip()}" if c["forbid_ids"] else f"Merge {t['id']}: {t['title']}"
        try:
            _gitops.merge_into(c["trunk"], branch, msg, repo=c["path"])
        except _gitops.GitError as err:
            return "blocked", (f"{c['name']}: {err}. {kept}: merge by hand"
                               + (f". Already landed: {', '.join(landed)}" if landed else ""))
        landed.append(f"{c['name']} {c['trunk']}")
        tips.append({"name": c["name"], "trunk": c["trunk"], "commit": _gitops.tip(c["trunk"], c["path"])})
        link = _nested.gitlink_at(branch, c["rel"]) if c["gitlink"] else None
        if c["gitlink"] and not (link and _gitops.is_ancestor(link, c["trunk"], c["path"])):
            # can't happen while the gitlink is the branch's tip (checked above) and that just merged
            return "blocked", (f"the gitlink {c['rel']} on {branch} ({(link or 'none')[:12]}) isn't on {c['name']}'s "
                               f"{c['trunk']} after its merge, so {branch} wasn't merged into {base}. {kept}. "
                               f"Already landed: {', '.join(landed)}")
    before = _gitops.tip(base)
    try:
        _gitops.merge_into(base, branch, f"Merge {t['id']}: {t['title']}"
                   + (f"\n\nAccepted by {accepted}" if accepted else ""), no_ff=bool(accepted))
    except _gitops.GitError as err:
        return "blocked", (f"{err}. {kept}: merge by hand"
                           + (f". Already landed: {', '.join(landed)}" if landed else ""))
    commit = _gitops.tip(base)
    _history.record("landed", t, base=base, branch=branch, commit=commit,
                    accepted_by=accepted, companions=tips)
    # T-887: the landing record goes on the task file, and in shared mode with the state branch.
    # Another clone's dispatch reads it and holds t's dependants until that clone has the code.
    # A merge that moved nothing brought no code, so it records none. A report_only task that
    # committed nothing is one: its dependants go by its status.
    if commit and commit != before:
        _tasks.record_landing(t["id"], commit, base)
    # A companion worktree sits inside the task's own, and removing that would take it along
    # and leave the companion a stale entry: remove those first.
    left = ""
    for c, pub in pubs:
        gone = _worker.drop_worktree(pub, branch, c["path"])
        if c["gitlink"] and not gone:  # an empty gitlink directory again, as a clean worktree has it
            Path(pub).mkdir(parents=True, exist_ok=True)
        left += gone
    left += _worker.drop_worktree(wt, branch) if not left else f"; left {wt} too"
    return "done", f"merged into {base}" + "".join(f" and {c['name']} {c['trunk']}" for c, _ in pubs) + left
