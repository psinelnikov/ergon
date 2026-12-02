"""Nested repos (gitlinks) and companion checkouts: which a task may touch, and moving a gitlink."""
import re

from . import config as _config
from . import gitops as _gitops
from . import history as _history


def gitlinks():
    return [l.split("\t", 1)[1] for l in _gitops.git("ls-files", "-s", raw=True).splitlines()
            if l.startswith("160000")]


NESTED_WHY = {  # why a gitlink isn't dispatchable (config.GITLINKS), and how to make it so
    "skip": "nested_skip in {cfg} opts it out of dispatch: take it off that list to dispatch the task",
    "missing": "it has no checkout at {path}: check it out there, on its trunk branch, to dispatch the task",
    "detached": "its checkout at {path} is on no branch: check out its trunk branch there (dispatch lands on "
                "the branch it's on) to dispatch the task",
}


def nested_problem(t, links):
    """Why t can't be dispatched for the nested repos (gitlinks) its touches: names, or None. A
    gitlink that is a companion (config.GITLINKS maps it to None) gets its own worktree (prepare);
    any other is empty in the task's worktree, and so is one under a directory touches: names."""
    for p in (x.strip("/") for x in t.get("touches") or []):
        for g in dict.fromkeys(list(_config.GITLINKS) + list(links)):
            if p == g or p.startswith(g + "/"):
                why = _config.GITLINKS.get(g, "missing")
                if why:
                    return (f"touches nested repo {g}, but "
                            + NESTED_WHY[why].format(cfg=_config.CONFIG_FILE, path=_config.HOME / g)
                            + ", or work it interactively")
            elif g.startswith(p + "/"):
                return (f"touches {p}, which holds nested repo {g}: name {g}, or paths in it, in touches: "
                        f"to dispatch the task, or work it interactively")
    return None


def companion_touch(t, c):
    """Does t's touches: name companion c (so its worker needs a checkout of it)?"""
    return any(p == k or p.startswith(k + "/")
               for p in (x.strip("/") for x in t.get("touches") or []) for k in c["touches"])


def has_checkout(c):
    return (c["path"] / ".git").exists()


# ---------- nested repos (gitlinks) ----------
# A companion whose path is a gitlink here (config.GITLINKS) lands like any companion, and the
# parent's pointer moves with it (T-370). Invariants: (1) the gitlink on task/<ID> is the nested
# task/<ID> tip whenever the gates run or the branch lands (done_checks blocks otherwise, and
# dispatch's own merges re-bump it, bump_gitlink), and land() merges the nested branch into its
# trunk before the parent branch into its base, so the gitlink that lands is reachable from the
# nested trunk; (2) a worker never commits in the shared nested checkout: it gets its own worktree
# (prepare), the guard refuses writes to the shared one, and done_checks blocks a commit on the
# nested trunk, not on the branch, that cites the task.

def gitlink_at(ref, rel, repo=None):
    """The commit ref's tree records at the gitlink rel, or None."""
    try:
        out = _gitops.git("ls-tree", ref, "--", rel, cwd=repo).split()
    except _gitops.GitError:
        return None
    return out[2] if len(out) >= 3 and out[0] == "160000" else None


def gitlink_problem(t, base, branch, c):
    """Why the gitlink c on the parent's branch doesn't hold (invariants above), or None. Raises GitError."""
    rel, tip, got = c["rel"], _gitops.git("rev-parse", branch, cwd=c["path"]), gitlink_at(branch, c["rel"])
    if got != tip:
        was = gitlink_at(base, rel)
        how = f"commit the bump in its worktree (`git add {rel}`) citing {t['id']}"
        if got == was:
            return (f"worker said done but {branch} doesn't bump nested repo {rel}: its gitlink is still "
                    f"{base}'s ({(got or 'none')[:12]}), not {rel}'s {branch} tip {tip[:12]}; {how}")
        return (f"worker said done but {branch}'s gitlink {rel} is {(got or 'none')[:12]}, not {rel}'s {branch} "
                f"tip {tip[:12]} (a stale bump); {how}")
    own = _gitops.git("log", "--no-merges", "--format=%B%x1e", f"{branch}..{c['trunk']}", raw=True, cwd=c["path"])
    if re.search(rf"\b{t['id']}\b", own):
        return (f"a commit on nested repo {rel}'s {c['trunk']} that isn't on {branch} cites {t['id']}: the worker "
                f"committed in the shared checkout {c['path']}, which workers never change")
    return None


def bump_gitlink(t, wt, branch, c, by="dispatch"):
    """Commit, in the parent's worktree wt, the gitlink c at the nested branch's tip, if the
    branch records another commit there. After a merge that moved the nested tip, so the gates
    rerun on (and land) a gitlink that points at the merge. Returns the bump commit or None.
    Raises GitError."""
    tip = _gitops.git("rev-parse", branch, cwd=c["path"])
    if gitlink_at(branch, c["rel"]) == tip:
        return None
    _gitops.git("update-index", "--cacheinfo", f"160000,{tip},{c['rel']}", cwd=wt)
    _gitops.git("commit", "-q", "-m", f"Bump {c['rel']} to {tip[:12]} ({t['id']})", cwd=wt)
    commit = _gitops.git("rev-parse", "HEAD", cwd=wt)
    _history.record("gitlink_bump", t, path=c["rel"], tip=tip, branch=branch, commit=commit, by=by)
    return commit


def bump_gitlinks(t, wt, branch, pubs, by="dispatch"):
    for c, _ in pubs:
        if c["gitlink"]:
            bump_gitlink(t, wt, branch, c, by)


def bumpable(base, files, pubs, repo=None):
    """Of the files a merge of base into the parent's branch conflicts in, the gitlinks a bump
    resolves: one the task has a worktree of, whose commit on base is on that repo's trunk. Once
    dispatch merges the trunk in there and bumps (bump_gitlink), the branch's gitlink descends from
    base's, and git fast-forwards it in the merge."""
    out = set()
    for c, _ in pubs:
        if c["gitlink"] and c["rel"] in files:
            theirs = gitlink_at(base, c["rel"], repo)
            if theirs and _gitops.is_ancestor(theirs, c["trunk"], c["path"]):
                out.add(c["rel"])
    return out
