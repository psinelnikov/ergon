"""Run-log stats and the status report."""
import argparse
import datetime
import fcntl
import fnmatch
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager
from pathlib import Path

from . import concepts as _concepts
from . import config as _config
from . import gitops as _gitops
from . import history as _history
from . import limits as _limits
from . import questions as _questions
from . import shared as _shared
from . import tasks as _tasks


RUN_LOG = re.compile(r"^(?P<id>[A-Z]+-\d+)-(?P<date>\d{4})(?P<m>\d{2})(?P<d>\d{2})-\d{6}(?:-\w+)?\.json$")


BREAKDOWN_LOG = re.compile(r"^(?P<id>E-\d+)-(?P<date>\d{4})(?P<m>\d{2})(?P<d>\d{2})-\d{6}(?:-\w+)?\.json$")


def _breakdown_totals(runs_dir, since, until, epic, sub="breakdown"):
    """{runs, cost} of the epic logs in <runs_dir>/<sub>/ (E-NNN-<time>.json; sub is "breakdown" or
    "resolve", an epic resolver's), in range; with epic, only that epic's. Never raises on a bad log."""
    out = {"runs": 0, "cost": 0.0}
    for log in sorted((Path(runs_dir) / sub).glob("*.json")):
        m = BREAKDOWN_LOG.match(log.name)
        if not m or (epic and m["id"] != epic):
            continue
        day = f"{m['date']}-{m['m']}-{m['d']}"
        if (since and day < since) or (until and day > until):
            continue
        out["runs"] += 1
        try:
            d = json.loads(log.read_text())
            out["cost"] += float(d.get("total_cost_usd") or 0) if isinstance(d, dict) else 0
        except (OSError, ValueError, TypeError):
            pass
    return out


def _looks_like_run_log(path):
    """Whether a runs/*.json whose name isn't RUN_LOG's still reads as a worker's log (a JSON object with
    `claude -p`'s "result" or "total_cost_usd" key), so a misnamed log is still reported as skipped while any
    other record kept there isn't. Invariant: every worker log `claude -p --output-format json` writes has
    at least one of those keys. Never raises."""
    try:
        d = json.loads(path.read_text())
    except (OSError, ValueError):
        return False
    return isinstance(d, dict) and ("result" in d or "total_cost_usd" in d)


def _cache_read(d):
    """usage.cache_read_input_tokens of a run log; 0 when usage or the field is missing or malformed (never skips a log)."""
    u = d.get("usage")
    n = u.get("cache_read_input_tokens") if isinstance(u, dict) else 0
    return n if isinstance(n, (int, float)) and not isinstance(n, bool) else 0


def _tokens(n):
    return f"{n / 1e6:.2f}M" if n >= 1e6 else f"{n / 1e3:.0f}K" if n >= 1e3 else f"{n:.0f}"


def aggregate_stats(runs_dir, tasks, since=None, epic=None, until=None, groups=None):
    """Per-tier numbers from the dispatch logs in runs_dir, joined with tasks (id -> meta).
    since / until: 'YYYY-MM-DD' (runs started that day or later / that day or earlier); epic: only that epic's tasks.
    Returns {"breakdown": {runs, cost} of the epic breakdown logs in runs_dir/breakdown/, "tiers": {tier: {runs, done, blocked, fixes, timeouts, cost, cache_read (summed tokens)}}, "repeat": {id: blocked
    count} for tasks blocked more than once, "skipped": logs that were unreadable, not JSON
    (and not a timeout), whose task is gone, or misnamed but shaped like a worker log}. Any other JSON in
    groups: task -> the row keys its runs count under, instead of its tier; "tiers" is then keyed by those. A run
    counts in full under each key, but once in "repeat" and "skipped". "fixes" counts the fix round logs.
    Any other JSON in runs_dir whose name isn't a run log's (e.g. dispatch.json) isn't a log and is ignored. A reviewer's log (<ID>-<time>-review[N].json) and
    a fix round's worker log (<ID>-<time>-fix<N>.json) add their cost to the task's row but
    aren't runs, and neither is a usage-limit stop (limits.stop) or a call that never reached the API (limits.unreachable). A run that ended `RESULT: asking` is a run, neither done nor blocked. Never raises on a bad log."""
    groups = groups or (lambda t: [t.get("tier") or "?"])
    tiers, per_task, skipped = {}, {}, 0
    for log in sorted(Path(runs_dir).glob("*.json")):
        m = RUN_LOG.match(log.name)
        if not m:
            skipped += _looks_like_run_log(log)  # some other record (e.g. dispatch.json) isn't a log: not skipped
            continue
        t = tasks.get(m["id"])
        if t is None:
            skipped += 1
            continue
        if epic and t.get("epic") != epic:
            continue
        day = f"{m['date']}-{m['m']}-{m['d']}"
        if (since and day < since) or (until and day > until):
            continue
        def rows():
            return [tiers.setdefault(k, {"runs": 0, "done": 0, "blocked": 0, "fixes": 0,
                                         "timeouts": 0, "cost": 0.0, "cache_read": 0}) for k in groups(t)]

        def add(**n):
            for row in rows():
                for k, v in n.items():
                    row[k] += v
        if re.search(r"-(review\d*|fix\d+)$", log.stem):
            fix = bool(re.search(r"-fix\d+$", log.stem))
            try:
                d = json.loads(log.read_text())
                if isinstance(d, dict):
                    fix = fix and not (_limits.stop(d) or _limits.unreachable(d))
                    add(cost=float(d.get("total_cost_usd") or 0))
            except (OSError, ValueError, TypeError):
                pass
            if fix:
                add(fixes=1)
            continue
        err = log.with_suffix(".err")
        try:
            timed_out = err.exists() and "timed out after" in err.read_text(errors="replace")
        except OSError:
            timed_out = False
        try:
            d = json.loads(log.read_text())
            if not isinstance(d, dict):
                raise ValueError
        except (OSError, ValueError):
            if not timed_out:
                skipped += 1
                continue
            d = {}
        if _limits.stop(d) or _limits.unreachable(d):  # a usage-limit stop or an API outage: not a run, neither blocked nor done; it was retried
            add(cost=float(d.get("total_cost_usd") or 0))
            continue
        text = d.get("result") or ""
        found = re.findall(r"^\W*RESULT:\s*(done|blocked|asking)\b", text, re.M)
        verdict = "blocked" if d.get("is_error") or not found else found[-1]
        add(runs=1, timeouts=timed_out, cost=float(d.get("total_cost_usd") or 0), cache_read=_cache_read(d))
        if verdict != "asking":  # a question parks the task; it isn't a block
            add(**{verdict: 1})
        if verdict == "blocked":
            per_task[t["id"]] = per_task.get(t["id"], 0) + 1
    return {"tiers": tiers, "skipped": skipped, "breakdown": _breakdown_totals(runs_dir, since, until, epic),
            "resolve": _breakdown_totals(runs_dir, since, until, epic, "resolve"),
            "repeat": {k: v for k, v in sorted(per_task.items()) if v > 1}}


def run_use(rows, tasks, since=None, until=None, epic=None, groups=None):
    """{group: limits use} of the task runs among history rows: workers, fix rounds and reviews,
    as aggregate_stats counts their logs (T-821). since / until / epic and groups as there."""
    groups = groups or (lambda t: [t.get("tier") or "?"])

    def key(r):
        t, d = tasks.get(r.get("task")), str(r.get("at") or "")[:10]
        if (t is None or _tasks.status_kind(r) not in ("workers", "reviews") or (since and d < since)
                or (until and d > until) or (epic and t.get("epic") != epic)):
            return None
        return groups(t)
    return _limits.by(rows, key)


def epic_use(rows, since=None, until=None, epic=None):
    """{"breakdown": use, "resolve": use} of the calls an epic makes itself: its breakdowns, and the
    resolvers and fix workers of its merge conflicts. They name the epic and no task."""
    def key(r):
        d = str(r.get("at") or "")[:10]
        if r.get("task") or not r.get("epic") or (since and d < since) or (until and d > until) or (epic and r["epic"] != epic):
            return None
        return {"breakdowns": "breakdown", "workers": "resolve"}.get(_tasks.status_kind(r))
    return _limits.by(rows, key)


NOT_IN_MAP = "not in the map"


def tier_raises(rows, since=None):
    """{task id: how many times its tier went up}, from history rows in order. A raise is an
    escalation, or an approval at a higher tier after a re-plan. Relies on every tier change leaving a `created`, `approved`
    (tier) or `escalated` (to) row. With since, only raises on rows of that day or later count."""
    rank, last, out = {t: i for i, t in enumerate(_tasks.TIERS)}, {}, {}
    for r in rows:
        key = {"created": "tier", "approved": "tier", "escalated": "to"}.get(r.get("event"))
        tid, tier = r.get("task"), r.get(key) if key else None
        if not tid or tier not in rank:
            continue
        if tid in last and rank[tier] > rank[last[tid]] and not (since and str(r.get("at") or "")[:10] < since):
            out[tid] = out.get(tid, 0) + 1
        last[tid] = tier
    return out


def component_stats(args, tasks):
    """`ergon stats --by component`. --since narrows the runs and tier raises, --epic narrows everything.
    A task counts in full under each of its components, so the rows don't add up to a total."""
    cmap = _concepts.load("ergon stats")
    keys = {tid: _concepts.components_of(t, cmap) or [NOT_IN_MAP] for tid, t in tasks.items()}
    r = aggregate_stats(_config.RUNS, tasks, since=args.since, epic=args.epic, groups=lambda t: keys[t["id"]])
    rows = _history.read()
    raises = tier_raises(rows, since=args.since)
    uses = run_use(rows, tasks, since=args.since, epic=args.epic, groups=lambda t: keys[t["id"]])
    w = max(len(k) for k in [*cmap["components"], NOT_IN_MAP, "component"]) + 2
    print(f"{'component':<{w}}{'tasks':>6}{'bugfix%':>9}{'runs':>6}{'blocked%':>10}{'fixes':>7}{'tier':>8}{'raises':>8}")
    pc = lambda n, d: f"{100 * n / d:.0f}%" if d else "-"
    for key in [*cmap["components"], NOT_IN_MAP]:
        mine = [t for tid, t in tasks.items() if key in keys[tid] and (not args.epic or t.get("epic") == args.epic)]
        row = r["tiers"].get(key) or {"runs": 0, "blocked": 0, "fixes": 0}
        ended = sorted((t.get("tier") for t in mine if t.get("status") == "done" and t.get("tier") in _tasks.TIERS),
                       key=_tasks.TIERS.index)
        print(f"{key:<{w}}{len(mine):>6}{pc(sum(t.get('category') == 'bugfix' for t in mine), len(mine)):>9}"
              f"{row['runs']:>6}{pc(row['blocked'], row['runs']):>10}{row['fixes']:>7}"
              f"{ended[(len(ended) - 1) // 2] if ended else '-':>8}{sum(raises.get(t['id'], 0) for t in mine):>8}")
    print_use("component", [(k, r["tiers"].get(k, {}).get("runs", 0), uses.get(k))
                            for k in [*cmap["components"], NOT_IN_MAP] if k in uses])
    print("\nA task counts under each of its components. tier: the median tier of its done tasks.")
    if r["skipped"]:
        print(f"\nskipped {r['skipped']} unreadable or unmatched log(s)")


CO_CHANGE_MIN = 3  # a pair seen in fewer tasks is left out
CO_CHANGE_EXAMPLES = 3


def co_change_stats(args, tasks):
    """`ergon stats --co-change`: the component pairs that tasks' citing commits changed together."""
    cmap = _concepts.load("ergon stats")
    index = _concepts.task_files(tasks)
    if index is None:
        raise SystemExit(f"ergon stats: git log on {_config.MAIN} could not be read")
    single, pairs = _concepts.co_change(index, cmap)
    rows = sorted((kv for kv in pairs.items() if len(kv[1]) >= CO_CHANGE_MIN), key=lambda kv: (-len(kv[1]), kv[0]))
    if not rows:
        print(f"(no component pair changed together in {CO_CHANGE_MIN} or more tasks)")
        return
    w = max(len(k) for k in [*cmap["components"], "component"]) + 2
    print(f"{'component':<{w}}{'component':<{w}}{'both':>6}{'first':>7}{'second':>8}  examples")
    for (a, b), ids in rows:
        print(f"{a:<{w}}{b:<{w}}{len(ids):>6}{len(single[a]):>7}{len(single[b]):>8}  {' '.join(ids[:CO_CHANGE_EXAMPLES])}")
    print("\nboth: tasks that changed both. first, second: all tasks that changed that component.")


def stats(args):
    tasks = _tasks.load(_config.ITEMS)
    if args.co_change:
        if args.by or args.since or args.epic or args.approver or args.approvers:
            raise SystemExit("ergon stats: --co-change doesn't go with other flags")
        return co_change_stats(args, tasks)
    if args.by:
        if args.approver or args.approvers:
            raise SystemExit("ergon stats: --by doesn't go with --approver or --approvers")
        return component_stats(args, tasks)
    r = aggregate_stats(_config.RUNS, tasks, since=args.since, epic=args.epic)
    rows = _history.read()
    print(f"{'tier':<8}{'runs':>5}{'done':>6}{'blocked':>8}{'block%':>8}{'timeouts':>9}{'cache/run':>11}")
    order = [*_tasks.TIERS, *(k for k in r["tiers"] if k not in _tasks.TIERS)]
    for tier in order:
        row = r["tiers"].get(tier)
        if not row:
            continue
        n = row["runs"] or 1  # only reviews: their worker run fell outside --since
        print(f"{tier:<8}{row['runs']:>5}{row['done']:>6}{row['blocked']:>8}{100 * row['blocked'] / n:>7.0f}%"
              f"{row['timeouts']:>9}{_tokens(row['cache_read'] / n):>11}")
    if not r["tiers"] and not r["breakdown"]["runs"] and not r["resolve"]["runs"]:
        print("(no runs)")
    uses = run_use(rows, tasks, since=args.since, epic=args.epic)
    print_use("tier", [(k, r["tiers"].get(k, {}).get("runs", 0), uses[k]) for k in order if k in uses])
    epics = epic_use(rows, since=args.since, epic=args.epic)
    for kind, label in (("breakdown", "epic breakdowns"), ("resolve", "epic resolvers")):
        b = r[kind]
        if b["runs"]:
            print(f"\n{label}: {b['runs']} run{'s' if b['runs'] != 1 else ''}, {_limits.text(epics.get(kind))}"
                  + " (not in the tier rows above)")
    main_checkout_section(args)
    from . import metrics as _metrics
    print("\ndone tasks per category: " + "  ".join(
        f"{k} {n}" for k, n in _metrics.done_by_category(tasks, args.epic).items()))
    if r["repeat"]:
        print("\nblocked more than once:")
        for tid, n in r["repeat"].items():
            print(f"  {tid} x{n}  {tasks[tid].get('title', '')}")
    if r["skipped"]:
        print(f"\nskipped {r['skipped']} unreadable or unmatched log(s)")
    prove_section(args)
    pyramid_section(args)
    approver_section(tasks, args)


def print_use(what, groups):
    """The share of each provider's limits per group, then per provider and model under it (T-821).
    groups: [(name, runs, use)]. A mean per run follows a group with runs."""
    if not groups:
        return
    print(f"\nshare of the limits per {what}: workers, fix rounds and reviews"
          f" ({_limits.ESTIMATE_NOTE})")
    for name, runs, use in groups:
        print(f"  {name:<8}{_limits.text(use)}"
              + (f"  (per run {_limits.text(_limits.add(use, factor=1 / runs))})" if runs else ""))
        print("\n".join(_limits.lines(use, "    ")))


def main_checkout_section(args):
    """One line: interactive sessions in the main checkout. Report only: budget_cap never sees them."""
    from . import transcripts
    m = transcripts.main_sessions(os.path.expanduser("~"), since=args.since,
                                  cache_path=str(_config.RUNS / "transcripts.json"))
    if not m["sessions"]:
        return
    t = m["tokens"]
    per = _limits.rates()  # a session records only its dollar cost: its share is estimated
    use = _limits.add(*(_limits.estimate(v, "claude", k, per) for k, v in m["models"].items())) \
        if m["models"] else _limits.estimate(m["cost"], "claude", None, per)
    line = (f"\nmain checkout sessions: {m['sessions']}, {_limits.text(use)}, cache-read {_tokens(t.get('cache_read', 0))}, "
            f"output {_tokens(t.get('output', 0))}")
    if len(m["models"]) > 1:
        line += " (" + "; ".join(f"{k} {_limits.pair(b)}" for k, b in sorted(use["claude"]["models"].items())) + ")"
    print(line + " (not counted in budget_cap)")


def layer_order(totals):
    return [*(k for k in _history.LAYERS if k in totals), *sorted(k for k in totals if k not in _history.LAYERS)]


def prove_section(args):
    """The red-on-base proof's runs, time and the fix rounds it caused. Prints nothing if it never ran."""
    rows = _history.read()
    p = _history.prove_stats(rows, since=args.since, epic=args.epic)
    if not p["runs"] and not p["waived"]:
        return
    mean = p["seconds"] / p["runs"] if p["runs"] else 0
    print(f"\nred-on-base proof (tests run on the base with only the branch's test files)")
    print(f"  runs {p['runs']}  red (proved) {p['red']}  green on the base {p['green']}  waived {p['waived']}")
    print(f"  time {p['seconds']:.1f}s (mean {mean:.1f}s a run)")
    owned, per = _limits.split(rows)[2], _limits.rates(rows)
    fixes = [r for r in rows if r.get("event") == "worker_end" and r.get("after") == "prove"
             and (not args.since or str(r.get("at") or "")[:10] >= args.since)
             and (not args.epic or r.get("epic") == args.epic)]  # as prove_stats counts them
    use = _limits.add(*(_limits.row_use(r, owned, per) for r in fixes))
    print(f"  fix rounds it sent back {p['fixes']}: {_limits.text(use)}, {p['fix_seconds']:.0f}s")


def pyramid_section(args):
    c = _history.catches(_history.read(), since=args.since, epic=args.epic)
    if not c["totals"] and not c["answers"]:
        return
    cols = layer_order(c["totals"])
    print("\ntrust pyramid (catches per layer, per week)")
    print(f"  {'week':<10}" + "".join(f"{k:>9}" for k in cols))
    for wk, w in c["weeks"].items():
        print(f"  {wk:<10}" + "".join(f"{w.get(k, 0):>9}" for k in cols))
    print(f"  {'total':<10}" + "".join(f"{c['totals'][k]:>9}" for k in cols))
    if c["late"] is not None:
        print(f"  caught by review + human: {100 * c['late']:.0f}% (the share hardening should drive down)")
    print(f"  answers to workers' questions (not catches): {c['answers']}")


MIX = {"easy": "e", "medium": "m", "hard": "h", "human": "hu"}


def _mix(tiers):
    order = [*_tasks.TIERS, *(k for k in tiers if k not in _tasks.TIERS)]
    return " / ".join(f"{MIX.get(k, k)} {tiers[k]}" for k in order if tiers.get(k)) or "-"


def approver_section(tasks, args):
    """Print each approver's signals (own record by default). Prints nothing without approvals."""
    from . import gates as _gates  # gates imports this module
    sig = _history.approver_signals(tasks, _history.read(), since=args.since, epic=args.epic)
    if not getattr(args, "approvers", False):
        name = getattr(args, "approver", None) or _gates.approver()
        sig = {name: sig[name]} if name in sig else {}
    if not sig:
        return
    pc = lambda n, d: f"{100 * n / d:.0f}%" if d else "-"
    print("\napprover signals (not verdicts: a block or veto can come from the environment, the code "
          "or the worker, not only the brief)")
    w = max(8, *(len(n) for n in sig)) + 2
    print(f"{'approver':<{w}}{'approved':>9}{'landed':>7}{'esc%':>6}{'block%':>8}{'asked%':>8}"
          f"{'fixes/landed':>13}{'sent back%':>11}  tier mix")
    for name, a in sorted(sig.items()):
        n = a["approved"]
        print(f"{name:<{w}}{n:>9}{a['landed']:>7}{pc(a['escalated'], n):>6}{pc(a['blocked'], n):>8}"
              f"{pc(a['asked'], n):>8}{(a['fails'] / a['landed'] if a['landed'] else 0):>13.2f}"
              f"{pc(a['sent_back'], n):>11}  {_mix(a['tiers'])}")
    for name, a in sorted(sig.items()):
        if not a["weeks"]:
            continue
        print(f"\n{name}, by ISO week of landing")
        for wk, v in sorted(a["weeks"].items()):
            print(f"  {wk}  landed {v['landed']}  esc {pc(v['escalated'], v['landed'])}  "
                  f"fixes/landed {v['fails'] / v['landed']:.2f}  {_mix(v['tiers'])}"
                  + ("  (n<3)" if v["landed"] < 3 else ""))


def last_note(t):
    """The last bullet under the task's ## Notes, or ''."""
    notes = _shared.split_notes(t.get("_body") or "")[1]
    bullets = [l[2:].strip() for l in notes if l.startswith("- ")]
    return bullets[-1] if bullets else ""


def epic_merge_stats(rows, since=None):
    """Gated epic merges (T-438's hold): {"runs", "red"}. Rows are history `verify` rows with
    merged true, task null and an epic set. A pass is one epic's run of such rows; a row whose
    round (default 1) is not above the previous row's for that epic starts a new pass (rows are in
    time order). A pass is red if any row has ok False. Never raises on odd rows."""
    out = {"runs": 0, "red": 0}
    last, red = {}, {}
    for r in rows:
        if r.get("event") != "verify" or r.get("merged") is not True or r.get("task") or not r.get("epic"):
            continue
        if since and str(r.get("at") or "")[:10] < since:
            continue
        e, rnd = r["epic"], r.get("round")
        rnd = rnd if isinstance(rnd, int) and not isinstance(rnd, bool) else 1
        if e not in last or rnd <= last[e]:
            out["runs"] += 1
            red[e] = False
        last[e] = rnd
        if r.get("ok") is False and not red[e]:
            red[e] = True
            out["red"] += 1
    return out


def report(args):
    tasks = _tasks.load(_config.ITEMS)
    mark = _config.STATE / ".report-last"
    since = args.since
    if since == "last":
        since = mark.read_text().strip() if mark.exists() else None
    cited = {}
    try:
        rows = _gitops.git("log", *_shared.log_all(), "--format=%h %s", *([f"--since={since}"] if since else []), raw=True)
    except _gitops.GitError:
        rows = ""
    for row in rows.splitlines():
        for tid in dict.fromkeys(re.findall(r"\bT-\d{3,}\b", row)):
            cited.setdefault(tid, []).append(row)
    width = min(shutil.get_terminal_size((80, 24)).columns, 100)
    clip = lambda text: text if len(text) <= width else text[:width - 1] + "…"
    out = []

    def section(title, lines, full=()):
        """full: indexes of lines printed whole, not clipped to the terminal (a question)."""
        if lines:
            out.append(f"{title}{' (since ' + since + ')' if since and title == 'Landed' else ''}")
            out.extend(l if n in full else clip(l) for n, l in enumerate(lines))
            out.append("")

    landed = []
    for i, t in sorted(tasks.items()):
        if t["status"] == "done" and (not since or i in cited):
            landed.append(f"  {i}  {t['title']}"
                          + ("" if _tasks.status_text(t, tasks) == "done" else f"  ({_tasks.status_text(t, tasks)})"))
            landed.extend(f"      {c['id']}  {c['status']:<8}  {_tasks.category(c):<8}  {c['title']}"
                          for c in _tasks.follow_ups(t, tasks))
            landed.extend(f"      {c}" for c in cited.get(i, [])[:3])
    section("Landed", landed)
    asking, full = [], set()
    for i, t in sorted(tasks.items()):
        if _tasks.is_asking(t):  # a worker's question: show it, not the last note
            asking.append(f"  {i}  {t['title']}  (`ergon answer {i}`)")
            qs = _questions.asked(t)[0]
            for n, (q, opts) in enumerate(qs, 1):
                full.add(len(asking))
                asking.append(f"      Q{n} {q}" + (f"  [{' | '.join(opts)}]" if opts else ""))
            if not qs:
                asking.append("      (no question found in its Notes)")
    section("Awaiting your answer", asking, full)
    blocked = []
    for i, t in sorted(tasks.items()):
        if t["status"] == "blocked" and not _tasks.is_asking(t):
            blocked.append(f"  {i}  {t['title']}")
            if last_note(t):
                blocked.append(f"      {last_note(t)}")
    section("Blocked", blocked)
    section("Awaiting acceptance", [f"  {i}  {t['title']}  (`ergon accept {i}` or `ergon reject {i} --reason R`)"
                                    for i, t in sorted(tasks.items()) if t["status"] == "review"])
    out[:] = [l for x in out for l in x.split("\n")]
    groups = {}
    for t in tasks.values():
        if t["status"] == "proposed":
            key = (t.get("epic") or "-", t.get("tier") or "?")
            groups[key] = groups.get(key, 0) + 1
    section("Awaiting approval", [f"  {sum(groups.values())} proposed"]
            + [f"    {e:<8} {tier:<7} {n}" for (e, tier), n in sorted(groups.items())] if groups else [])
    section("Human tasks ready", [f"  {_tasks.line(t, tasks).strip()}" for t in tasks.values()
                                  if t["status"] == "ready" and t.get("tier") == "human"])
    r = aggregate_stats(_config.RUNS, tasks, since=since[:10] if since else None)
    runs = sum(v["runs"] for v in r["tiers"].values())
    hist = _history.read()
    if runs:
        uses = run_use(hist, tasks, since=since[:10] if since else None)
        section("Usage", [f"  {_limits.text(_limits.add(*uses.values()))} over {runs} run(s)"]
                + [line for k, v in r["tiers"].items()
                   for line in [f"    {k:<7} {_limits.text(uses.get(k))}  {v['runs']} run(s)"]
                   + _limits.lines(uses.get(k), "      ")])
    m = epic_merge_stats(hist, since=since[:10] if since else None)
    if m["runs"]:
        section("Gated epic merges", [f"  {m['runs']} ran, {m['red']} red (feeds the T-438 hold)"])
    print("\n".join(out).rstrip() or "(nothing to report)")
    mark.write_text(datetime.datetime.now().isoformat(timespec="seconds") + "\n")
