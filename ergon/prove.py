"""The red-on-base proof: a branch's tests must fail without its change."""
import datetime
import fnmatch
import time

from . import config as _config
from . import gitops as _gitops
from . import harden as _harden
from . import history as _history
from . import runner as _runner
from . import worker as _worker


# ---------- the red-on-base proof ----------
# A green runtime gate proves little if the branch's tests would pass without its change. So after
# the gates go green, when a branch adds or changes a test file ([gates] tests), dispatch makes a
# scratch worktree (<worktrees>/<ID>-prove, always removed) at the branch's merge-base with its
# base, overlays only the branch's test files there, and runs the runtime gate: it must go red.
# The overlay is every test file the branch added, changed or deleted since the merge-base, by
# path: --no-renames, so a renamed test is the old path deleted and the new one added, and a
# shared fixture counts when it matches the patterns. A branch that only deletes tests has nothing
# to prove. Green there goes to a fix round; a worker that ends `RESULT: blocked — outside: <why>`
# (no behaviour to test: docs, a refactor) waives the proof for the rest of that dispatch, and the
# Notes say why. A task's `prove: no` (as at launch), a tier outside [gates] prove_tiers, a harden
# task (its own proof replays its incidents) or no runtime gate skips it.
# A branch whose every changed or deleted path is a test file is skipped too: the base with the
# overlay is then the tip's own tree, so the runtime gate would only repeat the green it just had.
# That skip gets a `prove` row (ok null, `waived` saying why), so stats count it as no run.

PROVE_NO = ("no", "false", "0")
PROVE_FILES_MAX = 20  # test files named in the reason and the history row; the rest are counted
PROVE_TESTS_ONLY = "skipped: the branch changes only test files"


def test_file_hit(path):
    """Is `path` (relative to the repo) one of the project's test files? fnmatch against [gates]
    tests, as protect is matched (a directory pattern covers what's under it), except that a pattern
    with no `/` matches a file or directory name at any depth, as .gitignore does (`spec` covers
    `src/spec/a.rb`), and a leading `**/` also matches at the root."""
    parts = path.split("/")
    return any(_config.protect_hit(path, p) or ("/" not in p and any(fnmatch.fnmatchcase(x, p) for x in parts))
               or (p.startswith("**/") and fnmatch.fnmatchcase(path, p[3:])) for p in _config.TESTS)


def prove_skip(t, tier=None):
    """Why the red-on-base proof never runs on t's branch, or None if it runs whenever the branch
    changes a test file. `t` is the task as it was at launch; `tier` the one that finished."""
    if not _config.TESTS:
        return "no [gates] tests"
    if str(t.get("prove") or "").strip().lower() in PROVE_NO:
        return "prove: no"
    if _harden.harden_ids(t):
        return "a harden task, proved by replaying its incidents"
    if t["tier"] not in _config.PROVE_TIERS and (tier or t["tier"]) not in _config.PROVE_TIERS:
        return f"tier {tier or t['tier']} isn't in [gates] prove_tiers"
    if not dict(_worker.gate_cmds(t)).get("runtime"):
        return "no runtime gate"
    return None


def test_changes(mb, tip):
    """What the branch changed since its merge-base: (test files added or changed, test files
    deleted, whether it also changed any other path)."""
    out = _gitops.git("diff", "--name-status", "-z", "--no-renames", "--no-ext-diff", mb, tip, raw=True)
    fields = out.split("\0")
    changed, deleted, other = [], [], False
    for st, path in zip(fields[0::2], fields[1::2]):
        if not path:
            continue
        if test_file_hit(path):
            (deleted if st.startswith("D") else changed).append(path)
        else:
            other = True
    return changed, deleted, other


def overlay(tree, tip, changed, deleted):
    """Put the branch's versions of these test files into the scratch tree: deletions first, so a
    file that replaced a directory (or the reverse) lands cleanly."""
    lit = lambda ps: [f":(literal){p}" for p in ps]
    for i in range(0, len(deleted), 200):
        _gitops.git("rm", "-q", "-r", "--ignore-unmatch", "--", *lit(deleted[i:i + 200]), cwd=tree)
    for i in range(0, len(changed), 200):
        _gitops.git("checkout", tip, "--", *lit(changed[i:i + 200]), cwd=tree)


def files_text(files):
    more = f" and {len(files) - PROVE_FILES_MAX} more" if len(files) > PROVE_FILES_MAX else ""
    return ", ".join(files[:PROVE_FILES_MAX]) + more


def run_prove(t, base, branch, rnd=None, tier=None):
    """The red-on-base proof (above) on t's branch, after its gates passed. Returns None if it holds,
    doesn't apply, or the branch changes no test file or only test files; else the reason, for a fix
    round. Records a `prove` history row whenever the gate runs, and when it is skipped for a
    test-only branch. Git errors propagate: the caller blocks on them."""
    if prove_skip(t, tier):
        return None
    tip = _gitops.git("rev-parse", branch)
    mb = _gitops.git("merge-base", base, tip)
    changed, deleted, other = test_changes(mb, tip)
    if (changed or deleted) and not other:
        _history.record("prove", t, ok=None, waived=PROVE_TESTS_ONLY, **_worker._round(rnd))
        print(f"  prove    {t['id']}  {PROVE_TESTS_ONLY}", flush=True)
        return None
    if not changed:
        return None
    cmd = dict(_worker.gate_cmds(t))["runtime"]
    start, mark = time.monotonic(), _runner.slot_waits()  # T-902: `seconds` leaves out slot waits
    _config.RUNS.mkdir(parents=True, exist_ok=True)
    log = _config.RUNS / f"{t['id']}-{datetime.datetime.now():%Y%m%d-%H%M%S}-prove.log"
    log.write_text(f"red-on-base proof of {t['id']}: runtime gate `{cmd}` on base {mb} with the test files of "
                   f"{tip} overlaid\nchanged: {' '.join(changed)}\ndeleted: {' '.join(deleted) or '-'}\n")
    with _harden.scratch_tree(t, mb, "prove") as tree:
        overlay(tree, tip, changed, deleted)
        code = _harden.proof_run(tree, cmd, log, "base + the branch's test files")
    ok = bool(code)  # red: the tests fail without the change. None, a timeout, proves nothing
    files = changed + deleted
    _history.record("prove", t, ok=ok, cmd=cmd, files=files[:PROVE_FILES_MAX], nfiles=len(files), exit=code,
                    **_runner.gate_times(start, mark), log=log, **_worker._round(rnd))
    print(f"  prove    {t['id']}  " + ("red on the base" if ok else "timed out on the base" if code is None
                                       else "GREEN on the base") + (f" (round {rnd})" if rnd and rnd > 1 else ""),
          flush=True)
    if ok:
        return None
    how = (f"timed out after {_worker.VERIFY_TIMEOUT // 60} min, which proves nothing; make a test fail fast instead"
           if code is None else "passed, so the branch's tests pass without its change")
    return (f"red-on-base proof: the runtime gate `{cmd}` on the base with only this branch's test files "
            f"({files_text(files)}) overlaid {how} (full output {log.relative_to(_config.HOME)})")
