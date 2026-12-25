"""The ordered event log: one JSON object per line in <state>/runs/history.jsonl.

Every row has `at` (ISO-8601, local time with its offset, to the second), `task` (T-NNN or
null), `epic` (E-NNN or null) and `event`; the rest depends on the event (the table in
skills/ergon/SKILL.md). The file only grows. Fields are only ever added, never renamed or
given a new meaning, so a reader must skip events and fields it doesn't know.

Rows are written from several processes (dispatch runs, `approve` in another terminal) and
from dispatch's worker threads, often outside the state lock, which isn't reentrant. So each
row is one os.write() on an O_APPEND descriptor, made under an flock on the history file
itself: no two rows interleave, and a reader never sees half a row except while it's written.
Recording never raises: a history that can't be written warns on stderr and the command goes on.
"""
import datetime
import fcntl
import json
import os
import re
import sys

from . import config as _config


def path():
    return _config.RUNS / "history.jsonl"


def log_path(rel):
    """Where the log that a row names as `rel` is now. A row stores the path from the main checkout, and a
    row from before T-918 names the runs folder at its old place. So only the part after `/runs/` counts,
    and it is read from the current runs folder. The history file itself is never rewritten.
    Invariant: this maps a name and checks nothing. A `..` after `/runs/` still leaves the runs folder, so
    a caller that opens or links the file resolves the result and checks it."""
    _, runs, name = str(rel).partition("/runs/")
    return _config.RUNS / name if runs else _config.HOME / str(rel)


def now():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def iso(epoch):
    """Epoch seconds as a local ISO timestamp, the form of a row's `at`."""
    return datetime.datetime.fromtimestamp(epoch).astimezone().isoformat(timespec="seconds")


def row(event, item=None, **fields):
    """The row for `event` about `item`, a task or epic dict (or None). Paths become strings
    relative to the main checkout."""
    tid = eid = None
    if item:
        if str(item.get("id", "")).startswith("E-"):
            eid = item["id"]
        else:
            tid, eid = item.get("id"), item.get("epic") or None
    out = {"at": now(), "task": tid, "epic": eid, "event": event}
    for k, v in fields.items():
        if hasattr(v, "relative_to"):  # a Path
            try:
                v = v.relative_to(_config.HOME)
            except ValueError:
                pass
            v = v.as_posix()
        out[k] = v
    return out


def record(event, item=None, **fields):
    """Append one event row. Never raises."""
    try:
        data = (json.dumps(row(event, item, **fields), ensure_ascii=False, default=str) + "\n").encode()
        p = path()
        p.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(p, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            while data:  # one write() in practice; a short write still finishes under the lock
                data = data[os.write(fd, data):]
        finally:
            os.close(fd)  # drops the flock too
    except Exception as err:  # noqa: BLE001 - history is a record, never a reason to stop
        print(f"ergon: couldn't record {event} in {path()}: {err}", file=sys.stderr)


def normalize_tiers(r):
    """Read old history without changing the log or any literal model names."""
    keys = ("from", "to") if r["event"] == "escalated" else ("tier", "reviewer")
    for key in keys:
        if key in r:
            r[key] = _config.difficulty(r[key])
    return r


def read(p=None):
    """Every well-formed row, in order. A torn or garbled line is skipped, not fatal."""
    p = p or path()
    out = []
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if isinstance(r, dict) and "event" in r:
                    out.append(normalize_tiers(r))
    except OSError:
        pass
    return out


# The rows that each record one run of a `claude -p` call dispatch makes, with its `cost` (USD):
# workers and their fix rounds and resolvers (worker_end), reviews, breakdowns, learn, prep (one
# `prepped` row sums its steps, whose own graded/filled/tagged rows are left out so nothing counts
# twice) and diagnoses. A row whose `by` names a hand-run command (`ergon breakdown`, `ergon learn`)
# isn't dispatch's and doesn't count; a row with no `by` does. `window` rows sum a run's calls again
# and never count. A new automatic call dispatch makes must write one of these rows, or budget_cap
# can't see it.
SPEND_EVENTS = ("worker_end", "review", "breakdown", "learned", "prepped", "diagnosed", "diagnose_failed")


def epoch(at):
    """A row's `at` as epoch seconds, or None when it doesn't read."""
    try:
        return datetime.datetime.fromisoformat(str(at)).timestamp()
    except ValueError:
        return None


def spend(rows, since=None):
    """[(epoch seconds, USD)] of dispatch's claude -p calls (SPEND_EVENTS) among `rows`, oldest
    first, from `since` (epoch seconds) on. Spend is read back from the history, never kept in a
    process, so a dispatch restarted after a crash sees what the last one spent. Never raises."""
    out = []
    for r in rows:
        if r.get("event") not in SPEND_EVENTS or r.get("by") not in (None, "dispatch"):
            continue
        cost, at = r.get("cost"), epoch(r.get("at"))
        if isinstance(cost, bool) or not isinstance(cost, (int, float)) or cost <= 0 or at is None:
            continue
        if since is None or at >= since:
            out.append((at, float(cost)))
    return sorted(out)


_OUTSIDE = re.compile(r"^outside:|Ctrl-C|dispatch was interrupted|past the \$[\d.]+ cap", re.I)
_STAMP = re.compile(r"^(?P<who>.*?)\s+(?P<day>\d{4}-\d{2}-\d{2})\s*$")


def _week(at):
    try:
        y, w, _ = datetime.date.fromisoformat(str(at or "")[:10]).isocalendar()
    except ValueError:
        return None
    return f"{y}-W{w:02d}"


LAYERS = ("guard", "static", "runtime", "prove", "weaken", "review", "human")


def reviewer_row(r):
    """Whether `r` is a row of the diff reviewer, the only `review` rows the reviewer stats count.
    A `human-command` row (review.VERIFY_KIND) verifies a human task's commands. No reviewer judged
    a branch there, so it is neither a veto nor a caught mistake. Its cost still counts as spend."""
    return r.get("event") == "review" and r.get("kind") != "human-command"


def catches(rows, since=None, epic=None, until=None):
    """Where mistakes were caught, from the history: {"weeks": {week: {layer: n}}, "totals": {layer: n},
    "answers": n, "late": share caught by review + human (None when nothing was caught)}.
    A failed `verify` row counts under its `layer` (an old row with none is `runtime`); a failed
    `review` is `review`; a failed `prove` row (tests green on the base) is `prove`; a `rejected` row
    going from review is `human`; a `guard` row (a refused tool call) is `guard`. Answers are counted apart:
    they're a human's input, not a caught mistake. Layers this reader doesn't know are kept as
    they come. Never raises on odd rows."""
    weeks, totals, answers = {}, {}, 0
    for r in rows:
        d = str(r.get("at") or "")[:10]
        if (since and d < since) or (until and d > until) or (epic and r.get("epic") != epic):
            continue
        ev = r.get("event")
        if ev == "verify" and r.get("ok") is False:
            layer = str(r.get("layer") or "runtime")
        elif reviewer_row(r) and r.get("verdict") == "fail":
            layer = "review"
        elif ev == "prove" and r.get("ok") is False:
            layer = "prove"
        elif ev == "rejected" and r.get("from") == "review":
            layer = "human"
        elif ev == "guard":
            layer = "guard"
        elif ev == "answered":
            answers += 1
            continue
        else:
            continue
        wk = _week(r.get("at"))
        if not wk:
            continue
        w = weeks.setdefault(wk, {})
        w[layer] = w.get(layer, 0) + 1
        totals[layer] = totals.get(layer, 0) + 1
    n = sum(totals.values())
    late = (totals.get("review", 0) + totals.get("human", 0)) / n if n else None
    return {"weeks": dict(sorted(weeks.items())), "totals": totals, "answers": answers, "late": late}


def prove_stats(rows, since=None, epic=None, until=None):
    """What the red-on-base proof (T-102) did and cost, from the history: {"runs", "red", "green"
    (green on the base, or timed out there), "waived", "seconds" (the proof runs' own time),
    "fixes", "fix_cost", "fix_seconds" (the worker rounds it sent back: worker_end rows with
    after "prove")}. Never raises on odd rows."""
    out = {"runs": 0, "red": 0, "green": 0, "waived": 0, "seconds": 0.0, "fixes": 0, "fix_cost": 0.0,
           "fix_seconds": 0.0}
    num = lambda v: float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.0
    for r in rows:
        d = str(r.get("at") or "")[:10]
        if (since and d < since) or (until and d > until) or (epic and r.get("epic") != epic):
            continue
        if r.get("event") == "prove":
            if r.get("waived"):
                out["waived"] += 1
                continue
            out["runs"] += 1
            out["red" if r.get("ok") is True else "green"] += 1
            out["seconds"] += num(r.get("seconds"))
        elif r.get("event") == "worker_end" and r.get("after") == "prove":
            out["fixes"] += 1
            out["fix_cost"] += num(r.get("cost"))
            out["fix_seconds"] += num(r.get("seconds"))
    return out


def approver_signals(tasks, rows, since=None, epic=None, until=None):
    """How the tasks each approver approved went, as counts of tasks:
    {name: {"approved", "tiers", "landed", "escalated", "blocked", "asked", "fails", "sent_back",
    "weeks": {week: {"landed", "tiers", "escalated", "fails"}}}}; `fails` counts the review fails
    of landed tasks. Rows outside since/until/epic are left out. A task with no `approved` row
    is attributed from its `approved:` stamp; one nobody can be found for goes under "(unknown)". A task approved by inheritance (`by: auto`)
    counts under its root's approver(s), or under "auto" when the root's can't be found.
    Never raises on odd rows."""
    keep = []
    for r in rows:
        d = str(r.get("at") or "")[:10]
        if (since and d < since) or (until and d > until) or (epic and r.get("epic") != epic):
            continue
        keep.append(r)
    by = {}
    for r in keep:
        by.setdefault(r.get("task"), []).append(r)
    has_row = {r.get("task") for r in rows if r.get("event") == "approved"}
    def stamp_names(text):
        m = _STAMP.match(re.sub(r"\s*sha256(?:v2)?:\S+\s*$", "", str(text or "")).strip())
        return [n.strip() for n in m["who"].split(" and ") if n.strip()] if m else []

    def root_names(root):
        """The human approvers an auto approval inherits from `root`, or [] if none can be found."""
        ap = [r for r in rows if r.get("event") == "approved" and r.get("task") == root and r.get("by") != "auto"]
        if ap:
            names = ap[-1].get("approvers") if isinstance(ap[-1].get("approvers"), list) else None
            return [str(n) for n in (names or [ap[-1].get("by")]) if n]
        return stamp_names((tasks.get(root) or {}).get("approved"))

    who_of = {}  # task -> (names, tier)
    for tid, trail in by.items():
        ap = [r for r in trail if r["event"] == "approved"]
        if ap:
            r = ap[-1]
            names = r.get("approvers") if isinstance(r.get("approvers"), list) and r["approvers"] else [r.get("by")]
            names = [str(n) for n in names if n]
            if r.get("by") == "auto" and r.get("root"):  # approved by inheritance: credit the root's approver
                names = root_names(r["root"]) or ["auto"]
            who_of[tid] = (names or ["(unknown)"], r.get("tier"))
    for tid, t in tasks.items():
        if tid in has_row or not t.get("approved"):
            continue
        if epic and t.get("epic") != epic:
            continue
        m = _STAMP.match(re.sub(r"\s*sha256(?:v2)?:\S+\s*$", "", str(t["approved"])).strip())
        if m and ((since and m["day"] < since) or (until and m["day"] > until)):
            continue
        names = stamp_names(t["approved"])
        am = re.match(r"^auto \S+ follow-up of T-\d+ \(root (T-\d+), ", str(t["approved"]))
        if am:  # an auto stamp: credit the root's approver
            names = root_names(am[1]) or ["auto"]
        who_of[tid] = (names or ["(unknown)"], None)
    out = {}
    for tid, (names, tier) in who_of.items():
        trail = by.get(tid, [])
        ev = lambda e: [r for r in trail if r["event"] == e]
        tier = tier or (tasks.get(tid) or {}).get("tier") or "?"
        landed = ev("landed")
        fails = sum(r.get("verdict") == "fail" for r in ev("review") if reviewer_row(r))
        blocked = any(not r.get("asked") and not _OUTSIDE.search(str(r.get("reason") or "")) for r in ev("blocked"))
        esc = bool(ev("escalated"))
        week = _week(landed[0]["at"]) if landed else None
        for name in dict.fromkeys(names):
            a = out.setdefault(name, {"approved": 0, "tiers": {}, "landed": 0, "escalated": 0, "blocked": 0,
                                      "asked": 0, "fails": 0, "sent_back": 0, "weeks": {}})
            a["approved"] += 1
            a["tiers"][tier] = a["tiers"].get(tier, 0) + 1
            a["landed"] += bool(landed)
            a["escalated"] += esc
            a["blocked"] += blocked
            a["asked"] += bool(ev("question"))
            a["fails"] += fails if landed else 0
            a["sent_back"] += any(r.get("from") == "review" and r.get("to") == "ready" for r in ev("rejected"))
            if week:
                w = a["weeks"].setdefault(week, {"landed": 0, "tiers": {}, "escalated": 0, "fails": 0})
                w["landed"] += 1
                w["tiers"][tier] = w["tiers"].get(tier, 0) + 1
                w["escalated"] += esc
                w["fails"] += fails
    return out
