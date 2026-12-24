"""The harden proof: a harden task's check must catch the incidents it was filed for."""
import datetime
import json
import re
import shutil
import subprocess
import time
from contextlib import contextmanager, nullcontext
from pathlib import Path

from . import config as _config
from . import gitops as _gitops
from . import history as _history
from . import runner as _runner
from . import weakening as _weakening
from . import worker as _worker


# ---------- the harden proof ----------
# A harden task (frontmatter `harden: [<incident id>, ...]`) turns incidents (weakening.save_incident)
# into a deterministic check. Its gates passing proves the check doesn't break the branch; that it
# catches the incidents needs a replay. So after the gates go green, in a scratch worktree, dispatch
# runs the harden layer's gate (`harden_layer:`, static by default) on:
#   - each incident's patch applied to the branch (plain, else a 3-way merge): it must go red;
#   - the same patch applied to the branch's merge-base, without the new check: it must be green,
#     or the red proves nothing about the check (the replay itself is broken, or an older gate
#     catches it already). This is what keeps a stale patch, merged onto a moved branch, honest;
#   - the merge-base with only the branch's gate-file changes ([gates] protect), no patch: green,
#     so the check flags the incident and not code already there.
# An incident whose patch can't be replayed both ways is reported, never passed: the worker gets a
# fix round to commit a minimal reproduction, <[gates] repros>/<incident id>.patch, a `git diff`
# against the branch that the check must flag. The proof replays it in the patch's place, and it
# lands with the task as the check's test. Only the main repo's patch is replayed, not a companion's.
# A harden task may change gate files, so one that adds check X can quietly weaken check Y (T-120).
# So once its own proof holds, every other reproduction kept on the merge-base (<[gates] repros>/
# *.patch, the tests earlier harden tasks landed) is replayed on the branch with the same gate. Red
# is caught. Green is a miss, and fails the proof as `harden` naming it, if the gate is red with it
# on the base (and green on the base alone): the branch stopped catching it. A reproduction that
# no longer applies is stale, and one the gate never caught on the base (another layer's) is
# inconclusive: both are reported in the `harden` row, neither fails the proof.

HARDEN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")  # an incident's file stem, no path in it
HARDEN_LAYERS = ("static", "runtime")


def harden_ids(t):
    """The incident ids a task's `harden:` names, in order."""
    v = t.get("harden") or []
    if isinstance(v, str):
        v = v.split(",")
    return list(dict.fromkeys(str(x).strip() for x in v if str(x).strip()))


def harden_layer(t):
    return str(t.get("harden_layer") or "static").strip()


def incident_files(iid):
    """(meta, patch path) of a saved incident, or None if it isn't in this clone's runs/."""
    if not HARDEN_ID.fullmatch(iid):
        return None
    d = _config.RUNS / "incidents"
    try:
        return json.loads((d / f"{iid}.json").read_text()), d / f"{iid}.patch"
    except (OSError, ValueError):
        return None


def repro_path(iid):
    return f"{_config.REPROS}/{iid}.patch"


def kept_repros(ref, skip=()):
    """The incident ids of the reproductions kept at `ref` (<[gates] repros>/<id>.patch, not in a
    subdirectory), sorted, but those in `skip`."""
    out = _gitops.git("ls-tree", "-z", ref, "--", f":(literal){_config.REPROS}/", raw=True)
    ids = []
    for ent in out.split("\0"):
        info, _, path = ent.partition("\t")
        name = path.rsplit("/", 1)[-1]
        if info.split(" ")[1:2] == ["blob"] and name.endswith(".patch") and HARDEN_ID.fullmatch(name[:-6]):
            ids.append(name[:-6])
    return sorted(i for i in set(ids) if i not in set(skip))


WORKER_HARDEN = """
This is a harden task. Turn each incident below into a deterministic check in this project (a lint
rule, an import boundary, a type, an arch test), never a sentence in a doc or a prompt. Put the
check in a gate file this task's touches: names. After the gates pass, dispatch proves the check
in a scratch worktree with the {layer} gate (`{cmd}`): with each incident's patch applied to this
branch it must go red; with the patch on the base, without your check, green (so the red is your
check's); and on the base with only your gate-file changes and no patch, green (so it flags the
incident, not code already there: don't rewrite existing code to satisfy it here). Incidents:
{incidents}
If an incident's patch no longer applies, the proof says so. Then commit a minimal reproduction at
`{repros}/<incident id>.patch`: a `git diff` against this branch that adds code your check must
flag, and that applies to the base too. The proof replays it in the patch's place, and it lands
with this task as the check's test. Then every other reproduction already in `{repros}/` is
replayed on this branch with the same gate: each must still go red, so don't weaken an older check.
"""


def harden_text(t):
    """The harden part of a harden task's worker prompt, or ''."""
    ids = harden_ids(t)
    if not ids:
        return ""
    layer = harden_layer(t)
    lines = []
    for iid in ids:
        got = incident_files(iid)
        if not got:
            lines.append(f"- {iid}: no such incident in {_config.RUNS / 'incidents'}")
            continue
        meta, patch = got
        lines.append(f"- {iid} (caught by {meta.get('layer')} on {meta.get('task')}): "
                     f"{str(meta.get('reason') or '')[:300]}; its patch is {patch}")
    return WORKER_HARDEN.format(layer=layer, cmd=dict(_worker.gate_cmds(t)).get(layer, "(none set)"),
                                incidents="\n".join(lines), repros=_config.REPROS)


ADD_TRIES = 5


def _tried(add):
    """add(try number), run again after a GitError up to ADD_TRIES times in all; the last one is raised."""
    for n in range(1, ADD_TRIES + 1):
        try:
            return add(n)
        except _gitops.GitError:
            if n == ADD_TRIES:
                raise
            time.sleep(0.1 * n)


def _clear_tree(path, cwd=None):
    """Remove whatever is at `path`, registered worktree or not."""
    try:
        _gitops.git("worktree", "remove", "--force", str(path), cwd=cwd)
    except _gitops.GitError:  # a failed add can leave a directory git doesn't know
        if path.exists():
            shutil.rmtree(path)


def add_scratch(path, ref):
    """`git worktree add --detach path ref`, tried up to ADD_TRIES times. Git doesn't lock
    .git/worktrees: a `git worktree prune` from another scratch tree (diagnoses run in parallel) can
    delete this one's half-made entry, and the add dies with "fatal: could not open
    '.git/worktrees/…' for writing". Relies on `path` being this scratch tree's alone, so whatever
    is left there is removed before a try. The last try's GitError is raised."""
    def add(_):
        if path.exists():
            _clear_tree(path)
        _gitops.git("worktree", "prune")  # a scratch tree a crash left behind is still registered
        _gitops.git("worktree", "add", "--detach", str(path), ref)

    _tried(add)


def add_worktree(path, branch, base, cwd=None):
    """`git worktree add` of `branch` at `path` in the repo `cwd`, cutting the branch from `base` if
    there is none, tried again as add_scratch is: the same prune race can fail a task's add.
    Invariants: a failed try may have made the branch, so each try looks again; what a failed try
    left at `path` is removed only if nothing, or an empty directory (a gitlink's), was there before
    the first, so files that were already there are never deleted; and no one else makes a worktree
    at `path` meanwhile (it is one task's, and one launch runs per task)."""
    fresh = not path.exists() or (path.is_dir() and not any(path.iterdir()))

    def add(n):
        if n > 1 and fresh:
            _clear_tree(path, cwd)
        new = not _gitops.branch_exists(branch, cwd)
        args = ["-b", branch, str(path), base] if new else [str(path), branch]
        _gitops.git("worktree", "add", *args, cwd=cwd)

    _tried(add)


def add_retried(*args, cwd=None):
    """`git worktree add *args` in the repo `cwd`, tried again as add_scratch is (the same prune
    race). It removes nothing between tries, so it is safe where another process may be adding the
    same path. Relies on git removing what its own failed add made."""
    _tried(lambda _: _gitops.git("worktree", "add", *args, cwd=cwd))


@contextmanager
def scratch_tree(t, ref, kind="harden"):
    """A detached worktree of `ref` at <worktrees>/<ID>-<kind>, removed after."""
    path = _config.WORKTREES / f"{t['id']}-{kind}"
    _config.WORKTREES.mkdir(parents=True, exist_ok=True)
    add_scratch(path, ref)
    try:
        yield path
    finally:
        try:
            _gitops.git("worktree", "remove", "--force", str(path))
        except _gitops.GitError:
            shutil.rmtree(path, ignore_errors=True)
            _gitops.git("worktree", "prune")


def reset_tree(tree, ref):
    _gitops.git("reset", "-q", "--hard", ref, cwd=tree)
    _gitops.git("clean", "-ffdxq", cwd=tree)


def apply_patch(tree, patch):
    """Apply a patch file in `tree`: "clean", "3-way" (a 3-way merge of it, no conflict left), or
    None if neither works."""
    for how, flags in (("clean", ["--index"]), ("3-way", ["--3way"])):
        r = subprocess.run(["git", "-C", str(tree), "apply", "--whitespace=nowarn", *flags, str(patch)],
                           capture_output=True, text=True)
        if r.returncode == 0:
            return how
    return None  # a failed 3-way merge may leave conflicts behind: the next reset_tree clears them


def proof_run(tree, cmd, log, title, wrap=None, env=None):
    """Run a gate command in the scratch tree; append its output to `log`. Returns its exit code
    (None on a timeout, which proves nothing either way). `wrap` is an argv prefix the shell runs
    under (repro_sandbox's), `env` the environment (dispatch's own when None). Raises runner.Killed
    when kill_workers() ended or refused the run: that proves nothing, so no caller may catch it as a red."""
    argv = [*wrap, "/bin/sh", "-c", cmd] if wrap else cmd
    # T-902: a gate run takes a [gates] jobs slot. Invariant: only a REPRO passes `env` (its scrubbed
    # one, repro.py), and a REPRO is no gate, so it takes none. The tree is scratch_tree's <ID>-<kind>.
    slot = _runner.gate_slot(Path(tree).name.rsplit("-", 1)[0], title) if env is None else nullcontext()
    try:
        with slot:
            r = _runner.run_gate(argv, shell=not wrap, cwd=tree, env=env, timeout=_worker.VERIFY_TIMEOUT)
        out, code = r.stdout + r.stderr, r.returncode
    except subprocess.TimeoutExpired:
        out, code = f"timed out after {_worker.VERIFY_TIMEOUT // 60} min\n", None
    with open(log, "a") as f:
        f.write(f"===== {title}: exit {code}\n{out}\n")
    return code


def replay(tree, cmd, log, iid, patch, tip, mb):
    """Replay one patch: (outcome, how, why). outcome is "caught" (red on the branch, green on the
    base without the check), "missed" (green on the branch) or "stale" (can't be replayed both ways;
    `why` says how)."""
    reset_tree(tree, tip)
    how = apply_patch(tree, patch)
    if not how:
        return "stale", None, "no longer applies to the branch, a 3-way merge included"
    code = proof_run(tree, cmd, log, f"{iid}: branch + patch ({how})")
    if code is None:
        return "stale", how, "the gate timed out on the branch with it applied"
    if code == 0:
        return "missed", how, None
    reset_tree(tree, mb)
    if not apply_patch(tree, patch):
        return "stale", how, "applies to the branch but not to its base, so it can't be checked without the check"
    code = proof_run(tree, cmd, log, f"{iid}: base + patch, without the check")
    if code != 0:
        return "stale", how, ("the gate is red on it even without the new check, so red proves nothing about "
                              "the check" if code is not None else "the gate timed out on the base with it applied")
    return "caught", how, None


def replay_kept(tree, cmd, log, iid, patch, tip, mb, base_green):
    """Replay a kept reproduction (one an earlier harden task landed): (outcome, why). outcome is
    "caught" (red on the branch), "missed" (green on the branch, red on the base, green on the
    base alone), "stale" (can't be replayed) or "inconclusive" (the base can't tell: green with it
    too, or red alone). `base_green()` runs the gate on the base alone, once."""
    reset_tree(tree, tip)
    how = apply_patch(tree, patch)
    if not how:
        return "stale", "no longer applies to the branch, a 3-way merge included"
    code = proof_run(tree, cmd, log, f"kept {iid}: branch + reproduction ({how})")
    if code is None:
        return "stale", "the gate timed out on the branch with it applied"
    if code != 0:
        return "caught", None
    reset_tree(tree, mb)
    if not apply_patch(tree, patch):
        return "stale", "applies to the branch but not to its base"
    code = proof_run(tree, cmd, log, f"kept {iid}: base + reproduction")
    if code is None:
        return "stale", "the gate timed out on the base with it applied"
    if code == 0:
        return "inconclusive", "the gate is green with it on the base too, so it never caught it (another layer's?)"
    if not base_green():
        return "inconclusive", "the gate is red on the base without it, so red there proves nothing"
    return "missed", None


def gate_file_changes(mb, tip):
    names = _gitops.git("diff", "--name-only", "-z", "--no-renames", mb, tip, raw=True)
    return [p for p in names.split("\0") if p and _weakening.gate_file_hit(p)]


def run_harden(t, base, branch, rnd=None):
    """The harden proof (above) on a harden task's branch, after its gates passed. Returns None if
    it holds (or `t` isn't a harden task), else (reason, fixable): what the worker can fix (a miss,
    a stale patch, a red base) goes to a fix round; a missing incident or gate blocks. Records a
    `harden` history row whenever it replays. Git errors propagate: the caller blocks on them."""
    ids = harden_ids(t)
    if not ids:
        return None
    layer = harden_layer(t)
    if layer not in HARDEN_LAYERS:
        return f"harden proof: harden_layer {layer!r} isn't one of {', '.join(HARDEN_LAYERS)}", False
    cmd = dict(_worker.gate_cmds(t)).get(layer)
    if not cmd:
        return (f"harden proof: harden_layer is {layer} but no {layer} gate is set "
                f"([gates] {layer} in {_config.CONFIG_FILE})"), False
    bad = [i for i in ids if not HARDEN_ID.fullmatch(i)]
    if bad:
        return f"harden proof: {', '.join(bad)} isn't an incident id (a file stem in runs/incidents)", False
    tip = _gitops.git("rev-parse", branch)
    mb = _gitops.git("merge-base", base, tip)
    repro_on = lambda iid: subprocess.run(["git", "-C", str(_config.REPO), "cat-file", "-e", f"{tip}:{repro_path(iid)}"],
                                          capture_output=True).returncode == 0
    missing = [i for i in ids if not incident_files(i) and not repro_on(i)]
    if missing:
        return (f"harden proof: no incident {', '.join(missing)} in {_config.RUNS.relative_to(_config.HOME)}/incidents "
                f"(incidents stay in the clone that saw them) and no reproduction at "
                f"{', '.join(repro_path(i) for i in missing)} on the branch"), False
    start, mark = time.monotonic(), _runner.slot_waits()  # T-902: `seconds` leaves out slot waits
    _config.RUNS.mkdir(parents=True, exist_ok=True)
    log = _config.RUNS / f"{t['id']}-{datetime.datetime.now():%Y%m%d-%H%M%S}-harden.log"
    log.write_text(f"harden proof of {t['id']}: {layer} gate `{cmd}`, branch {tip}, base {mb}\n")
    caught, missed, stale, problems, via = [], [], [], [], {}
    with scratch_tree(t, tip) as tree:
        for iid in ids:
            tries, why_stale = [], []
            got = incident_files(iid)
            if got:
                tries.append(("its patch", got[1]))
            if repro_on(iid):
                text = _gitops.git("show", f"{tip}:{repro_path(iid)}", raw=True)
                rp = log.with_name(f"{log.stem}-{iid}.patch")
                rp.write_text(text)
                tries.append((f"its reproduction {repro_path(iid)}", rp))
            for what, patch in tries:
                outcome, how, why = replay(tree, cmd, log, iid, patch, tip, mb)
                if outcome == "stale":
                    why_stale.append(f"{what} {why}")
                    continue
                via[iid] = what + (" (3-way)" if how == "3-way" else "")
                if outcome == "caught":
                    caught.append(iid)
                else:
                    missed.append(iid)
                    problems.append(f"missed {iid}: the gate stayed green with {via[iid]} applied to the branch; "
                                    f"make the check flag it")
                break
            else:
                stale.append(iid)
                problems.append(f"{iid} can't be replayed: {'; '.join(why_stale)}; commit a minimal reproduction "
                                f"at `{repro_path(iid)}` (a `git diff` against the branch that the check must flag "
                                f"and the base without it doesn't)")
        reset_tree(tree, mb)
        files = gate_file_changes(mb, tip)
        for p in files:
            if subprocess.run(["git", "-C", str(_config.REPO), "cat-file", "-e", f"{tip}:{p}"],
                              capture_output=True).returncode == 0:
                _gitops.git("checkout", tip, "--", f":(literal){p}", cwd=tree)
            else:
                _gitops.git("rm", "-q", "--ignore-unmatch", "--", f":(literal){p}", cwd=tree)
        if _gitops.git("write-tree", cwd=tree) == _gitops.git("rev-parse", f"{tip}^{{tree}}"):
            base_ok = True  # the branch is only gate-file changes: its gates just passed on this very tree
        else:
            base_ok = proof_run(tree, cmd, log, "base + the branch's gate-file changes, no patch") == 0
        if not base_ok:
            problems.append(f"the gate isn't green on the base with only the branch's gate-file changes "
                            f"({', '.join(files) or 'none'}) and no patch: the check flags code already there "
                            f"(or the base is red); make it flag the incidents only")
        kept, kept_why, alone = {}, {}, []
        if not problems:  # its own proof holds: now the reproductions earlier harden tasks kept

            def base_green():
                if not alone:
                    reset_tree(tree, mb)
                    alone.append(proof_run(tree, cmd, log, "base alone, for the kept reproductions") == 0)
                return alone[0]

            for iid in kept_repros(mb, skip=ids):
                rp = log.with_name(f"{log.stem}-kept-{iid}.patch")
                rp.write_text(_gitops.git("show", f"{mb}:{repro_path(iid)}", raw=True))
                try:
                    kept[iid], why = replay_kept(tree, cmd, log, iid, rp, tip, mb, base_green)
                finally:
                    rp.unlink(missing_ok=True)  # the base holds it: no copy per proof left in runs/
                if why:
                    kept_why[iid] = why
                if kept[iid] == "missed":
                    problems.append(f"missed kept reproduction {iid} ({repro_path(iid)} on the base): the {layer} "
                                    f"gate stayed green with it applied to the branch but goes red with it on the "
                                    f"base, so this branch stopped catching it; keep the older check flagging it")
    ok = not problems
    _history.record("harden", t, ok=ok, layer=layer, cmd=cmd, incidents=ids, caught=caught, missed=missed,
                    stale=stale, base_ok=base_ok, via=via, kept=kept, kept_why=kept_why,
                    **_runner.gate_times(start, mark), log=log, **_worker._round(rnd))
    tally = {o: sum(1 for v in kept.values() if v == o) for o in ("caught", "missed", "stale", "inconclusive")}
    print(f"  harden   {t['id']}  {layer}: caught {len(caught)} of {len(ids)}"
          + ("" if base_ok else ", red on the base")
          + ("; kept reproductions: " + ", ".join(f"{n} {o}" for o, n in tally.items() if n) if kept else "")
          + (f" (round {rnd})" if rnd and rnd > 1 else ""), flush=True)
    if ok:
        return None
    return (f"harden proof ({layer} gate `{cmd}`) failed: {'; '.join(problems)} "
            f"(full output {log.relative_to(_config.HOME)})"), "harden"
