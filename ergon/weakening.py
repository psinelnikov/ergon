"""The weakening check: a branch may not edit or silence a gate."""
import datetime
import fnmatch
import json
import subprocess
import sys
import time

from . import config as _config
from . import gitops as _gitops
from . import harden as _harden
from . import history as _history
from . import runner as _runner
from . import tasks as _tasks
from . import worker as _worker


# ---------- the weakening check ----------
# The cheapest way past a gate is to edit the gate: turn a lint rule off, add a `# noqa`, skip a
# test. So before static, a deterministic check reads the branch's diff against its base (and each
# companion's against its trunk): a changed gate file ([gates] protect, and .ergon/config.toml always) or
# an added line matching a [gates] suppress regex, in any file, is a veto. Naming a gate file in
# touches: exempts its change: that is what a harden task is, approved, naming the file. Naming a
# file exempts a marker added to it only in a harden task (`harden:` set, T-118): most of what an
# ordinary task edits is in its touches:, so if naming were enough it could silence a check in
# nearly any file it changes. `harden:` is human-only like touches: (`set` and the guard refuse
# it, and it is in the brief digest), so a worker can't opt itself in. It reads the
# task as it was at launch (like accept), so a worker that adds the file to its own touches: since
# gets nowhere in that run. Nor in the next (T-117): only an entry a human approved counts. Each
# `approved` history row records the touches: it approved, and a launch records them too when no
# row since the last approval has (a task stamped by hand, or approved before rows held them), so
# an entry added to the file after that is no exemption until a human runs `ergon approve` again.
# The guard refuses the edit in the first place; this holds when the guard was bypassed, and in
# local mode, where no brief digest notices. This check is on what lands; guarding gate files at
# the tool call is the guard hook's side (T-069).
# One exemption (T-121): a harden task's own reproduction, repro_path(<id>) for each id in its
# harden: (as at launch), in the main repo. It is the incident's bad diff, so it may well hold the
# marker the incident was about, and no one can name it in touches: before the proof asks for it.
# Exactly those files: anything else under [gates] repros, or a task with no harden:, is checked.
# harden: is recorded beside touches: and read back the same way (T-162): only the ids a human
# approved make a task a harden task here and exempt their reproductions, so a worker that adds
# an id to its own harden: (the guard bypassed) gets neither until a human approves it again.
# An ordinary task with a real need for a marker (a re-export's `# noqa: F401`) names the file in
# `suppress_ok:` (T-160): exactly that file, as names_file reads a path (no directory, no glob),
# exempts its added markers, harden task or not. It exempts nothing else: not a gate-file change,
# not a kept reproduction. It is human-only like harden: (`set` and the guard refuse it, and it is
# in the brief digest), and recorded beside touches: and harden: on the same rows, so an entry a
# worker adds to its own suppress_ok: (the guard bypassed) exempts nothing until a human approves.

def gate_file_hit(path, c=None):
    """The [gates] protect pattern a changed file falls under, or None. `path` is relative to its
    repo; a companion's file is tried as `<companion path>/<path>` too. fnmatch, as [[protect]]
    does (a directory pattern covers what's under it), and a pattern with no `/` also matches the
    file's name in any directory, as .gitignore does."""
    cands = [path] + ([f"{c['rel']}/{path}"] if c else [])
    name = path.rsplit("/", 1)[-1]
    for p in _config.GATE_FILES:
        if any(_config.protect_hit(x, p) for x in cands) or ("/" not in p and fnmatch.fnmatchcase(name, p)):
            return p
    return None


def names_file(t, path, c=None, pattern=None, key="touches"):
    """Does t's touches: (or `key`: suppress_ok) name this file: the path itself (a companion's as
    `<name>/<path>` or `<companion path>/<path>`), or the protect pattern it falls under, as
    written? A directory or a wider glob doesn't: a gate file is named on purpose or not at all."""
    names = {touch_key(x) for x in (suppress_ok_paths(t) if key == "suppress_ok" else t.get(key) or [])}
    roots = [""] if c is None else [k + "/" for k in c["touches"]]
    cands = {r + path for r in roots} | ({r + pattern for r in roots} | {pattern} if pattern else set())
    return bool(names & cands)


def touch_key(x):
    """A touches: entry as names_file and the brief digest compare it."""
    return str(x).strip().strip("/")


def suppress_ok_paths(t):
    """The files a task's `suppress_ok:` names (T-160), as touch_key, in order."""
    v = t.get("suppress_ok") or []
    if isinstance(v, str):
        v = v.strip().strip("[]").split(",")
    return list(dict.fromkeys(k for k in (touch_key(x) for x in v) if k))


def approval_record(t):
    """What an `approved` history row records of t, and a launch's `dispatched` row too
    (approved_touches, approved_harden and approved_suppress_ok read it back): its touches:,
    harden: and suppress_ok: as they are, and its brief digest (diagnose's retry reads it back:
    a task goes back to ready only on the brief that was approved)."""
    return {"touches": list(t.get("touches") or []), "harden": _harden.harden_ids(t), "suppress_ok": suppress_ok_paths(t),
            "digest": _tasks.brief_digest(t), "digest_label": _tasks.digest_label(t)}


def _approved(t, key, rows=None):
    """The list a human approved for t's `key` (touches, harden or suppress_ok), or None if nothing recorded
    it. The last `approved` row decides; one without that list (from before rows held it) resets
    the record, and then the first `dispatched` row after it that has one stands in for it."""
    rec = None
    for r in _history.read() if rows is None else rows:
        if r.get("task") != t.get("id"):
            continue
        got = r.get(key) if isinstance(r.get(key), list) else None
        if r.get("event") == "approved":
            rec = got
        elif r.get("event") == "dispatched" and rec is None:
            rec = got
    return rec


def approved_touches(t, rows=None):
    """The touches: entries (as touch_key) a human approved for t, or None if nothing recorded
    them (see _approved)."""
    rec = _approved(t, "touches", rows)
    return None if rec is None else {touch_key(x) for x in rec}


def unapproved_touches(t, rows=None):
    """t's touches: entries no human approved (added to the file since approved_touches), in file
    order; [] when nothing is recorded yet (the launch records them)."""
    ok = approved_touches(t, rows)
    return [] if ok is None else [x for x in t.get("touches") or [] if touch_key(x) not in ok]


def approved_harden(t, rows=None):
    """The harden: ids a human approved for t, or None if nothing recorded them (see _approved)."""
    rec = _approved(t, "harden", rows)
    return None if rec is None else {str(x).strip() for x in rec}


def unapproved_harden(t, rows=None):
    """t's harden: ids no human approved (added to the file since approved_harden), in file order;
    [] when nothing is recorded yet (the launch records them)."""
    ok = approved_harden(t, rows)
    return [] if ok is None else [i for i in _harden.harden_ids(t) if i not in ok]


def approved_suppress_ok(t, rows=None):
    """The suppress_ok: files a human approved for t, or None if nothing recorded them (see
    _approved). A row from before rows held suppress_ok resets the record like any other list."""
    rec = _approved(t, "suppress_ok", rows)
    return None if rec is None else {touch_key(x) for x in rec}


def unapproved_suppress_ok(t, rows=None):
    """t's suppress_ok: files no human approved (added to the file since approved_suppress_ok), in
    file order; [] when nothing is recorded yet (the launch records them)."""
    ok = approved_suppress_ok(t, rows)
    return [] if ok is None else [x for x in suppress_ok_paths(t) if x not in ok]


def added_lines(rng, path, repo=None):
    """The lines `git diff <rng>` adds to `path`, as text. --text so no .gitattributes setting
    hides a file's lines as binary."""
    diff = _gitops.git("diff", "-U0", "--text", "--no-color", "--no-ext-diff", "--no-textconv",
                       "--no-renames", rng, "--", f":(literal){path}", raw=True, cwd=repo)
    lines, hunks = [], False
    for line in diff.splitlines():
        if line.startswith("@@"):
            hunks = True
        elif hunks and line.startswith("+"):
            lines.append(line[1:])
    return lines


def own_repros(t, rows=None):
    """The reproductions t's harden: lets past the gate-file and marker checks: repro_path(id) for
    each well-formed incident id it names that a human approved (unapproved_harden), as main repo
    paths; empty for a task with no harden:."""
    late = set(unapproved_harden(t, rows))
    return {_harden.repro_path(i) for i in _harden.harden_ids(t) if _harden.HARDEN_ID.fullmatch(i) and i not in late}


def _on_base(ref, path):
    """Is `path` a file at `ref`? (a kept reproduction a branch changes or deletes, T-161)"""
    try:
        _gitops.git("cat-file", "-e", f"{ref}:{path}")
        return True
    except _gitops.GitError:
        return False


def weakening(t, base, branch, pubs=()):
    """The weakening check on t's branch: [] if it passes, else one finding per file, each naming
    the file as touches: would. `t` is the task as it was at launch; only its touches: entries a
    human approved (unapproved_touches) exempt a file: from the gate-file check in any task, and
    from the suppression-marker check only in a harden task (T-118), one with a harden: id a human
    approved (T-162). A harden task's own reproductions (own_repros) pass both of those unnamed,
    but not the kept-reproduction check (T-161) if the base already has one. A file the task's
    approved suppress_ok: names passes the marker check, harden task or not (T-160)."""
    rows = _history.read()
    found, late, repros = [], {touch_key(x) for x in unapproved_touches(t, rows)}, own_repros(t, rows)
    hlate = unapproved_harden(t, rows)
    harden = bool(set(_harden.harden_ids(t)) - set(hlate))
    ok = dict(t, touches=[x for x in t.get("touches") or [] if touch_key(x) not in late])
    since = (f" (touches: names it only since its approval, so it doesn't count: a human approves the new "
             f"touches: with `ergon approve {t.get('id')}`)")
    hsince = (f" (harden: names {', '.join(hlate)} only since its approval, so it doesn't count: a human "
              f"approves the new harden: with `ergon approve {t.get('id')}`)") if hlate else ""
    late_repros = {_harden.repro_path(i) for i in hlate if _harden.HARDEN_ID.fullmatch(i)}
    slate = set(unapproved_suppress_ok(t, rows))
    sok = dict(t, suppress_ok=[x for x in suppress_ok_paths(t) if x not in slate])
    ssince = (f" (suppress_ok: names it only since its approval, so it doesn't count: a human approves the "
              f"new suppress_ok: with `ergon approve {t.get('id')}`)")
    for c, repo, trunk in [(None, None, base)] + [(c, c["path"], c["trunk"]) for c, _ in pubs]:
        rng = f"{trunk}...{branch}"
        files = _gitops.git("diff", "--name-only", "-z", "--no-renames", rng, raw=True, cwd=repo)
        for path in (p for p in files.split("\0") if p):
            shown = path if c is None else f"{c['name']}/{path}"
            own = c is None and path in repros
            pattern = gate_file_hit(path, c)
            named = names_file(ok, path, c, pattern)
            note = since if late and not named and names_file(t, path, c, pattern) else ""
            note += hsince if c is None and path in late_repros else ""
            if pattern and not named and not own:
                found.append(f"{shown} changed (a gate file: protect `{pattern}`){note}")
                continue
            if c is None and not named and path.startswith(f"{_config.REPROS}/") and _on_base(trunk, path):
                found.append(f"{shown} changed or deleted (a kept reproduction on the base; touches: must name it){note}")
                continue
            if own or not _config.SUPPRESS or (harden and named) or names_file(sok, path, c, key="suppress_ok"):
                continue
            if not harden and named:
                note = (" (touches: names it, but that allows a marker only in a harden task, or in a file "
                        "suppress_ok: names)" + (hsince if hlate else ""))
            elif not harden and not (c is None and path in late_repros):
                note = ""
            if slate and names_file(t, path, c, key="suppress_ok"):
                note += ssince
            hits = []
            for line in added_lines(rng, path, repo):
                rx = next((r for r in _config.SUPPRESS if r.search(line)), None)
                if rx:
                    hits.append((rx, line))
            if hits:
                rx, line = hits[0]
                more = f" (and {len(hits) - 1} more line(s))" if len(hits) > 1 else ""
                found.append(f"{shown} adds a suppression marker (suppress `{rx.pattern}`): "
                             f"`{line.strip()[:120]}`{more}{note}")
    return found


WEAKEN_MAX = 8  # findings quoted in the reason; the rest are counted


def run_weakening(t, base, branch, pubs, rnd=None, tier=None, merged=False):
    """The weakening check as a gate: None on a pass, else the reason, after a failed `verify`
    row (layer `weaken`; `merged: true` on a merge with a moved base) and an incident. Git
    errors propagate: the caller blocks on them."""
    start = time.monotonic()
    found = weakening(t, base, branch, pubs)
    if not found:
        return None
    _history.record("verify", t, ok=False, cmd="weakening check", layer="weaken",
                    seconds=round(time.monotonic() - start, 1), log=None, findings=found, **_worker._round(rnd),
                    **_merged(merged))
    more = f"; and {len(found) - WEAKEN_MAX} more" if len(found) > WEAKEN_MAX else ""
    failed = (f"verify (weakening check) vetoed the branch: it weakens a gate its task doesn't allow it to: "
              f"{'; '.join(found[:WEAKEN_MAX])}{more}")
    save_incident(t, "weaken", failed, base, branch, pubs, tier=tier)
    return failed


def save_incident(t, layer, reason, base, branch, pubs=(), log=None, tier=None):
    """Keep a caught mistake in a form a check can run against: <state>/runs/incidents/<ID>-<time>.patch
    (`git diff base...branch` now) and .json (task, layer, reason, log, base, tip, tier), and an
    `incident` history row naming both. A companion's diff goes in <ID>-<time>-<name>.patch. Only
    git diff, so it is fast and offline; never raises. Layers: runtime, review, weaken, reject."""
    try:
        d = _config.RUNS / "incidents"
        d.mkdir(parents=True, exist_ok=True)
        stem = f"{t['id']}-{datetime.datetime.now():%Y%m%d-%H%M%S}"
        n = 1
        while (d / f"{stem}.json").exists():
            n += 1
            stem = f"{t['id']}-{datetime.datetime.now():%Y%m%d-%H%M%S}-{n}"
        tip = _gitops.git("rev-parse", branch)
        base_sha = _gitops.git("rev-parse", base)
        patch = d / f"{stem}.patch"
        patch.write_text(_gitops.git("diff", f"{base_sha}...{tip}", raw=True))
        companions = []
        for c, _ in pubs:
            cp = d / f"{stem}-{c['name']}.patch"
            cp.write_text(_gitops.git("diff", f"{c['trunk']}...{branch}", raw=True, cwd=c["path"]))
            companions.append({"name": c["name"], "patch": cp.relative_to(_config.HOME).as_posix(),
                               "base": _gitops.tip(c["trunk"], c["path"]), "tip": _gitops.tip(branch, c["path"])})
        meta = d / f"{stem}.json"
        log = _history.row("x", None, log=log)["log"] if log else None  # a Path becomes repo-relative text
        meta.write_text(json.dumps({"task": t["id"], "layer": layer, "reason": reason, "log": log,
                                    "base": base_sha, "tip": tip, "tier": tier or t.get("tier"),
                                    "companions": companions}, indent=2, ensure_ascii=False) + "\n")
        _history.record("incident", t, layer=layer, reason=reason, patch=patch, meta=meta, tier=tier or t.get("tier"))
    except Exception as err:  # noqa: BLE001 - an incident is a record, never a reason to stop
        print(f"ergon: couldn't save an incident for {t['id']}: {err}", file=sys.stderr)


def _merged(merged):
    """The history's `merged` field: set only on a gate row of a pass on a merge with a moved base."""
    return {"merged": True} if merged else {}


def _run_gate(t, wt, layer, cmd, rnd, merged=False):
    """Run one gate and record its `verify` row. Returns None when it is green, else the reason.
    Raises runner.Killed, with no row and no log, when kill_workers() ended or refused the gate."""
    if not isinstance(cmd, str):
        # Invariant: a gate is one shell string. A list with shell=True runs only its first item.
        failed = f"verify ({layer} gate) isn't one shell command (got {type(cmd).__name__}); join the commands with `&&`"
        _history.record("verify", t, ok=False, cmd=repr(cmd), layer=layer, seconds=0, log=None, exit=None,
                        **_worker._round(rnd), **_merged(merged))
        return failed
    start, mark = time.monotonic(), _runner.slot_waits()
    try:
        with _runner.gate_slot(t["id"], f"{layer} gate" + (" on the merge" if merged else "")):
            r = _runner.run_gate(cmd, shell=True, cwd=wt, timeout=_worker.VERIFY_TIMEOUT)
        out, code = r.stdout + r.stderr, r.returncode
    except subprocess.TimeoutExpired as e:
        text_of = lambda b: (b.decode(errors="replace") if isinstance(b, bytes) else b) or ""
        out, code = f"{text_of(e.stdout)}{text_of(e.stderr)}\ntimed out after {_worker.VERIFY_TIMEOUT // 60} min\n", None
    times = _runner.gate_times(start, mark)  # `seconds` leaves out the wait for a slot, `waited` holds it
    if code == 0:
        _history.record("verify", t, ok=True, cmd=cmd, layer=layer, **times, log=None, **_worker._round(rnd),
                        **_merged(merged))
        return None
    _config.RUNS.mkdir(parents=True, exist_ok=True)
    log = _config.RUNS / f"{t['id']}-{datetime.datetime.now():%Y%m%d-%H%M%S}-verify.log"
    log.write_text(out)
    _history.record("verify", t, ok=False, cmd=cmd, layer=layer, **times, log=log, exit=code,
                    **_worker._round(rnd), **_merged(merged))
    tail = " | ".join(l.strip() for l in out.strip().splitlines()[-5:])[-400:]
    how = "timed out" if code is None else f"failed (exit {code})"
    return f"verify ({layer} gate) `{cmd}` {how}: {tail} (full output {log.relative_to(_config.HOME)})"


def run_verify(t, wt, rnd=None, merged=False):
    """Run the gates (see gate_cmds) in the task worktree, in order, stopping at the first red.
    Returns None if all pass or none is set, else a reason naming the layer; full output goes
    to <state>/runs/. `merged` marks the rows of a pass on a merge with a moved base."""
    for layer, cmd in _worker.gate_cmds(t):
        failed = _run_gate(t, wt, layer, cmd, rnd, merged)
        if failed:
            return failed
    return None
