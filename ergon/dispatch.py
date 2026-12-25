"""Headless workers: prepare, run, verify, review, land."""
import argparse
import builtins
import json
import os
import re
import signal
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

from . import awake as _awake
from . import breakdown as _breakdown
from . import budget as _budget
from . import claims as _claims
from . import concepts as _concepts
from . import config as _config
from . import runner as _runner
from . import conflicts as _conflicts
from . import epic_conflict as _epic_conflict
from . import fix_rounds as _fix_rounds
from . import found as _found
from . import gates as _gates
from . import gitops as _gitops
from . import grade as _grade
from . import harden as _harden
from . import history as _history
from . import landing as _landing
from . import learn as _learn
from . import limits as _limits
from . import nested as _nested
from . import policies as _policies
from . import priority as _priority
from . import prove as _prove
from . import questions as _questions
from . import report as _report
from . import review as _review
from . import shared as _shared
from . import standing as _standing
from . import status as _status
from . import tasks as _tasks
from . import unit as _unit
from . import usage_limit as _usage_limit
from . import weakening as _weakening
from . import worker as _worker

# ---------- dispatch ----------
# Each ready task gets a worktree at <worktrees>/<ID> on branch task/<ID>, cut from its epic
# branch (created as a ref, never checked out here) or from the trunk for a task with no epic.
# A headless `claude -p --agent task-<tier>` works it and commits there. The dispatcher alone
# moves status: doing when it launches, then done once the branch merges into its base, or
# blocked (worktree and branch kept for you) on anything else. A merge conflict goes back to the
# worker first (conflict rounds, below), and blocks only once those run out.
# A task whose touches: names a companion repo also gets its own worktree of that repo's
# checkout, on a task/<ID> branch there too, which lands on the companion's local trunk first.
# No code is ever pushed. In shared mode the state branch is, to claim tasks (see "claims").


def print(*args, sep=" ", end="\n", file=None, flush=False):
    """builtins.print, with the text and `end` in one write.

    Worker threads and the main thread write progress lines at the same time. builtins.print writes
    `end` on its own, so another line can get in before it. A reader then sees two lines as one, and
    the second line has no `doing` or `done` at its start. Invariant: one call, one write."""
    builtins.print(sep.join(map(str, args)) + end, end="", file=file, flush=flush)


SLEEP_FACTOR = 2  # a loop iteration that took over this many --intervals of wall clock slept or stalled
SLEEP_FLOOR = 60  # seconds: a tiny --interval (tests) must not make a slow scan look like a sleep


def slept_gap(prev, now, interval):
    """Invariant: the loop iterates every ~0.25s, so a wall-clock gap beyond SLEEP_FACTOR x interval
    between two iterations (at least SLEEP_FLOOR) can only be a system sleep or a stall. Returns the gap in seconds, else 0."""
    gap = now - prev
    return gap if gap > max(SLEEP_FACTOR * interval, SLEEP_FLOOR) else 0


def slept_lines(start, end, paused):
    """The log lines for a gap start..end (epoch). `paused` is the usage-limit reset held (0 = none):
    one that fell inside the gap resumes late, and says by how much."""
    hrs = (end - start) / 3600
    lines = [f"  slept    {time.strftime('%H:%M', time.localtime(start))}→"
             f"{time.strftime('%H:%M', time.localtime(end))} ({hrs:.1f}h)"]
    if start < paused <= end:
        lines.append(f"  limit    reset {_limits.clock(paused, now=end)} passed while asleep; "
                     f"resuming {int((end - paused) // 60)}m late")
    return lines


def history_size():
    """The history file's size in bytes, 0 if there's none yet. Rows are only ever appended."""
    try:
        return os.path.getsize(_history.path())
    except OSError:
        return 0


def history_since(offset):
    """(byte offset, row) for each well-formed history row starting at or after `offset`."""
    out = []
    try:
        with open(_history.path(), "rb") as f:
            f.seek(offset)
            pos = offset
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    r = None
                if isinstance(r, dict) and "event" in r:
                    out.append((pos, _history.normalize_tiers(r)))
                pos += len(line)
    except OSError:
        pass
    return out


# ---------- API outages (T-552) ----------
# A worker, fix round, conflict round or reviewer whose call couldn't reach the API
# (limits.unreachable) is no fault of the task's, and no usage limit either. Its task goes back to
# `ready` (park_offline) with a Notes line and an `offline` history row holding what its restart
# needs: the fields park_limited's `limited` row holds, so resume_limited restarts either. Not
# blocked, so no diagnosis (its once-per-approval retry stays unused) and no human task; no round
# used up; worktree, branch and `approved:` stay. The run that saw it launches nothing that calls
# the API (task, fix round, review, conflict round, until-done round, breakdown, learn, diagnosis,
# prep, epic finish) until a probe (limits.reachable) gets an answer: the first probe one --interval
# (at least 1s) later, each next wait twice the last, up to limits.OUTAGE_MAX. The task's next
# launch restarts the step it stopped at: its session resumed if resume_choice() allows, else a
# fresh worker told to carry on. A run that starts while such a task waits probes before launching.
# Invariant: an `offline` row counts only while it is the task's newest `offline`, `dispatched`,
# `approved` or `status` row (offline_row()): its relaunch, a re-approval or a status a human set
# (`ergon set`) retires it, and the next launch starts afresh on the kept branch.
# Shared mode (T-561): the row, branch and worktree stay in this clone, so the park Note names it
# (claims.hold_parked) and every other clone's dispatch leaves the task alone (claims.offline_hold).
OFFLINE = "offline"  # the verdict, and the history event park_offline records

OUTAGE_PROMPT = ("Your work on {id} during {what} stopped because dispatch couldn't reach the API ({text}). It "
                 "can again now.\n{round}Carry on from where you were on branch `{branch}` in {wt}: check "
                 "`git status` and `git log`, then finish.\n{tail}")

OUTAGE_LINES = ("An earlier run on this task stopped during {what} because dispatch couldn't reach the API "
                "({text}); it can again now. Its commits are on this branch and its uncommitted changes in the "
                "worktree: carry on from where it was and finish the task.\n{round}")


def offline_row(t, rows=None):
    """The `offline` history row that t's next launch restarts from, or None (see OFFLINE)."""
    for r in reversed(_history.read() if rows is None else rows):
        if r.get("task") == t["id"] and r.get("event") in (OFFLINE, "dispatch_claimed", "dispatched", "approved", "status"):
            return r if r["event"] == OFFLINE else None
    return None


def carried_row(t, rows=None):
    """offline_row(), if this clone's next launch of t carries on from it, else None. In shared mode
    the row is local and can be stale (T-580: a human released the hold and another clone ran it), so
    only a hold on this clone, which the claim refuses to anyone else, says it still stands. The
    launch, the dry run and parked_offline() all ask here."""
    row = offline_row(t, rows)
    if row and _config.SHARED and _claims.offline_hold(t) != _tasks.clone_id():
        return None
    return row


def parked_offline(tasks):
    """IDs of the ready tasks an API outage stopped, which this clone's next launch carries on
    (carried_row(): in shared mode only those it holds)."""
    rows = _history.read()
    return sorted(i for i, t in tasks.items() if t.get("status") == "ready" and carried_row(t, rows))


def park_offline(t, info, wt, branch, pubs, tier, escalated=None):
    """A step an API outage stopped (info["offline"]: unreachable()'s, or the pause that held the
    step back): set t back to ready with a Notes line and an `offline` history row. Worktree and
    branch stay; `approved:` is untouched. Caller holds the state lock."""
    off, step, session = info.get("offline") or {}, info.get("step") or "worker", info.get("session")
    cur = _tasks.load(_config.ITEMS)[t["id"]]
    cur["status"] = "ready"
    for k in ("answered", _usage_limit.LIMITED):  # a launch drops both; a ready task holds neither
        cur.pop(k, None)
    _worker.add_note(cur, f"offline: dispatch couldn't reach the API during {_usage_limit.limit_step_text(step)} "
                          f"({off.get('text', '')}); back to ready, not a fault of the task: a dispatch carries it on "
                          f"once a probe reaches the API, nothing to do. {_conflicts.kept_note(wt, branch, pubs)} "
                          f"(log {info.get('log')}" + (f", `claude --resume {session}` in {wt}" if session and info.get("cli") != "codex" else "") + ")")
    _tasks.dump(cur, _tasks.TASK_KEYS)
    _history.record(OFFLINE, t, step=step, session=session, log=info.get("log"), tier=tier, text=off.get("text"),
                    kind=info.get("kind"), fixing=info.get("fixing"),
                    cli=off.get("cli", "claude"), review_route=info.get("review_route"),
                    found=[[a, b, c] for a, b, c in info.get("found") or []],
                    evidence=[list(e) for e in info.get("evidence") or []],
                    decided=[list(d) for d in info.get("decided") or []], escalated=escalated,
                    rnd=info.get("rnd"), vfixes=info.get("vfixes"), vetoes=info.get("vetoes"),
                    gate_fails=info.get("gate_fails"),
                    **({"conflict": info["conflict"]} if info.get("conflict") and str(step).startswith("conflict ")
                       else {}))


# ---------- a doing task whose dispatch died (T-650) ----------
# A dispatch that dies between a task's launch and its end (a crash, kill -9, a reboot) leaves the
# task at `doing` with its branch and worktree, and nothing else ever moves it again. The next
# dispatch run in this clone, at its first scan (in shared mode, after that scan's sync), puts each
# such task back to `ready` with a Notes line naming its branch and worktree and a `stranded`
# history row. Its next launch reuses both (worker.prepare), so the earlier run's commits stay, and
# it goes through the worker, gates, review and human accept like any launch: recovery itself lands
# nothing, merges nothing and deletes nothing.
# Invariants:
# - a task is stranded only if it is at `doing`, its newest `dispatched`, `status` or `approved` row
#   in this clone's history is a `dispatched` row (this clone launched it, and no human set its
#   status or approved it since), and the process of the dispatch that launched it is gone. That is
#   the `pid` of its launch's `dispatched` row (written since T-650; a fix, conflict or until-done
#   round's own `dispatched` row comes from the same process and carries none). A live pid, this
#   run's own included, is a dispatch still running it: left alone. A launch row with no pid (from
#   before T-650) names no process, so that task is left alone too, and the scan says how to free it.
# - in shared mode the task's newest claim commit on the state branch (claims.claim's body: "Claimed
#   by <clone> in <checkout> (<pid>-<nonce>)"), read after the sync, must be this clone's, in this
#   checkout, by that pid. A claim another clone or checkout made since holds the task there.
# - in shared mode the recovered task stays this clone's (T-652): the Note names it (claims.hold_parked,
#   under the same lock, so in the same state commit as the move to ready), and every other clone's
#   dispatch leaves it alone (claims.offline_hold) until this clone's claim, or a human, releases it.
# - a task whose worktree still has a live process group that the dead dispatch's run_proc started
#   (worker.live_procs, T-651: workers run in sessions of their own, so kill -9 of dispatch doesn't end
#   them) stays at `doing` this run, so no second worker starts in that worktree while it writes.
STRANDED = "stranded"  # the history event recover_stranded records


def stranded(tasks, rows=None):
    """[(task, pid)] for each `doing` task in `tasks` this clone launched whose dispatch process is gone
    (see the invariants above), and [(task, why)] for those left alone that a human may need to free."""
    rows = _history.read() if rows is None else rows
    newest, pid = {}, {}
    for r in rows:
        tid = r.get("task")
        if tid and r.get("event") in ("dispatch_claimed", "dispatched", "status", "approved"):
            newest[tid] = r
            if r["event"] not in ("dispatch_claimed", "dispatched"):
                pid.pop(tid, None)
            elif isinstance(r.get("pid"), int) and not isinstance(r.get("pid"), bool):
                pid[tid] = r["pid"]  # the launch's; a round's row carries none, so it keeps the launch's
    gone, unknown = [], []
    for tid, t in sorted(tasks.items(), key=lambda kv: _tasks.id_key(kv[0])):
        r = newest.get(tid)
        if t.get("status") != "doing" or not r or r["event"] not in ("dispatch_claimed", "dispatched"):
            continue
        if tid not in pid:
            unknown.append((t, "its launch predates T-650, so no dispatch process is on record for it"))
        elif not _status.pid_alive(pid[tid]):
            gone.append((t, pid[tid]))
    return gone, unknown


def claim_is_ours(t, pid):
    """Shared mode: t's newest claim commit on the state branch was made by this clone, in this
    checkout, by dispatch process `pid` (claims.claim's commit body)."""
    try:
        rel = Path(t["_path"]).resolve().relative_to(_config.STATE.resolve()).as_posix()
        body = _shared.git("log", "-1", "--format=%B", "--grep=^Claimed by ", "--", rel, raw=True)
    except (ValueError, _gitops.GitError):
        return False
    return f"Claimed by {_tasks.clone_id()} in {_config.HOME} ({pid}-" in body


def recover_stranded():
    """Put each stranded task (stranded()) back to ready with a Notes line, a `stranded` history row
    and a line on stdout; say why each other `doing` task this clone launched is left alone. Returns
    the IDs put back. Caller holds the state lock (in shared mode, after the scan's sync)."""
    gone, unknown = stranded(_tasks.load(_config.ITEMS))
    rows = {r["task"]: r for r in _history.read() if r.get("event") in ("dispatch_claimed", "dispatched") and r.get("task")}
    back, busy = [], []
    for t, pid in gone:
        r = rows[t["id"]]
        wt, branch = r.get("worktree"), r.get("branch")
        live = _runner.live_procs(_config.HOME / wt) if wt else []
        if live:  # T-651: a worker the dead dispatch started still runs (and may write) in its worktree
            busy.append((t, pid, live))
            continue
        if _config.SHARED and not claim_is_ours(t, pid):
            unknown.append((t, "its newest claim on the state branch isn't this clone's dispatch that launched it"))
            continue
        kept = (f"Branch {branch} and worktree {wt} kept"
                + "".join(f" ({c} worktree {wt}/{c})" for c in r.get("companions") or []))
        cur = _tasks.load(_config.ITEMS)[t["id"]]
        cur["status"] = "ready"
        _worker.add_note(cur, f"stranded: the dispatch that ran it (pid {pid}) stopped before the task ended; "
                              f"back to ready, and the next launch carries it on from its kept work through the "
                              f"gates, review and accept any launch needs. {kept}")
        _tasks.dump(cur, _tasks.TASK_KEYS)
        if _config.SHARED:  # T-652: only this clone has the work, so only it may carry it on
            _claims.hold_parked(t["id"])
        _history.record(STRANDED, cur, pid=pid, branch=branch, worktree=wt, dispatched=r.get("at"))
        print(f"  stranded {t['id']}  its dispatch (pid {pid}) stopped before it ended: back to ready; "
              f"{kept}, and its next launch carries it on", flush=True)
        back.append(t["id"])
    for t, pid, live in busy:
        groups = ", ".join(str(g) for g in live)
        print(f"  doing    {t['id']}  left at doing: its dispatch (pid {pid}) stopped, but a worker it started "
              f"still runs in its worktree (process group {groups}). The first dispatch run after it ends puts "
              f"the task back to ready; `kill -- -{live[0]}` ends it now", flush=True)
    for t, why in unknown:
        print(f"  doing    {t['id']}  left at doing: {why}. If no dispatch is running it, "
              f"`ergon set {t['id']} status=ready` lets one launch it again on its kept branch", flush=True)
    return back


def dispatch(args):
    """`ergon dispatch`: --status, --stop and --standing (T-332) here; a run in run_dispatch."""
    if getattr(args, "status", False):
        return _standing.standing_status(args)
    if getattr(args, "stop", False):
        return _standing.standing_stop(args)
    if getattr(args, "unit", None):
        return _unit.unit(args)
    if getattr(args, "foreground", False) and not getattr(args, "standing", False):
        raise SystemExit("--foreground goes with --standing (it is what a login unit runs)")
    if getattr(args, "write", False):
        raise SystemExit("--write goes with --unit")
    if getattr(args, "standing", False):
        return _standing.standing_start(args)
    role = getattr(args, "standing_role", None)
    if role == "supervisor":
        return _standing.standing_supervise(args)
    if role == "loop":
        try:
            return run_dispatch(args)
        except Exception:  # noqa: BLE001 - the supervisor restarts a crashed loop; it needs to know it crashed
            import traceback
            traceback.print_exc()
            sys.stdout.flush()
            raise SystemExit(_standing.STANDING_CRASH)
    if _unit.unit_serve(args):  # T-467: a bare `ergon dispatch` runs in a set-up login service
        return
    try:
        return run_dispatch(args)
    finally:  # T-467: a person's run, wherever it ran, leaves a loaded login service on
        _unit.unit_revive(args)


def sigint_handler(stops, standing):
    """The SIGINT handler of run_dispatch: the first signal stops launching, the second kills the workers.

    Invariant (T-913): the handler takes no lock the main thread may hold. A second signal can run it again
    inside the first run, so Event.set() (its Condition lock) would hang. The stop state goes first, and the
    kill goes before the print, because a print inside a print raises RuntimeError."""
    def on_sigint(signum, frame):
        stops.append(1)
        first = len(stops) == 1
        if not first:
            _runner.kill_workers()
        try:
            print("\n  interrupt: no new launches; waiting for running workers "
                  f"({'--stop' if standing else 'Ctrl-C'} again kills them and marks them blocked)"
                  if first else "\n  interrupt: killing running workers", flush=True)
        except RuntimeError:  # reentrant call inside the stdout buffer: a signal hit the first print
            pass
    return on_sigint


def run_dispatch(args):
    from . import prep as _prep  # here, not at the top: prep reads config, which imports this module
    from . import diagnose as _diagnose  # likewise: diagnose imports this module
    if _config.BUDGET_ERROR:
        raise SystemExit(f"refused: {_config.BUDGET_ERROR}")
    if args.jobs is None:  # None in argparse, so --standing can tell a flag given from its default
        args.jobs = 3
    if args.interval is None:
        args.interval = 30
    args.budget = _budget.call_budget(args)
    if args.watch and args.dry_run:
        raise SystemExit("--watch and --dry-run don't combine")
    args.until_done = max(0, getattr(args, "until_done", 0) or 0)
    # T-235: a plain run with no --max drains the queue (every eligible task, follow-ups included,
    # until nothing runs and nothing is launchable); --max N or --watch keep their own bounds.
    args.drain = args.max is None and not args.watch
    if args.max is None:
        args.max = float("inf")
    fu_cap = float("inf") if args.drain else _config.FOLLOW_UPS  # follow_ups is ignored when draining
    if _config.REPO != _config.HOME and not args.dry_run:  # a dry run only reads, so any checkout will do
        raise SystemExit(f"run dispatch from the main checkout ({_config.HOME})")
    # T-374: one dispatcher per checkout. While a standing dispatch holds the lock, a plain or --watch
    # run would be a second dispatcher writing the same dispatch/status.json. Only the standing loop
    # itself (its supervisor holds the lock) and a --dry-run (it only reads) run beside it.
    if not args.dry_run and getattr(args, "standing_role", None) != "loop":
        held = _standing.standing_holder()
        if held is not None:
            if not held.get("pid"):
                raise SystemExit("refused: a standing dispatch is starting or stopping in this checkout; "
                                 "try again in a moment")
            raise SystemExit(f"refused: a standing dispatch runs in this checkout: pid {held['pid']}, log "
                             f"{held.get('log')}. `ergon dispatch --status` says what it does, "
                             f"`ergon dispatch --stop` stops it")
    claims = bool(_config.SHARED) and not args.dry_run  # a dry run reads local state and pushes nothing
    if claims and _gates.in_agent_shell():
        raise SystemExit("refused: running inside an agent shell. In shared mode dispatch claims tasks by "
                         "pushing the team's queue, so a human starts it from their own terminal.")
    if claims and not _shared.joined():
        raise SystemExit(f"{_config.STATE} isn't a worktree of {_shared.branch()} yet, so dispatch can't claim "
                         f"tasks: run `ergon sync --join` (or `ergon sync --init`) first")
    if not args.dry_run:
        _config.RUNS.mkdir(exist_ok=True)
        _config.WORKTREES.mkdir(parents=True, exist_ok=True)
        _gitops.git("worktree", "prune")
        for c in _config.COMPANIONS:  # forget companion worktrees whose directory is gone (a removed task worktree)
            if _nested.has_checkout(c):
                _gitops.git("worktree", "prune", cwd=c["path"])
    # hold_by = "component" (T-144): overlapping touches hold two tasks apart only when they share a
    # component too (hold()). Read once a run; a setting or map that doesn't hold refuses the run.
    cmap = _concepts.hold_map("ergon dispatch")
    fmap = _concepts.fn_map()  # function-level touches (T-145) count only when this map lists them
    links, epics = _nested.gitlinks(), _tasks.load(_config.EPICS)
    ids = set(args.ids.split(",")) if args.ids else None
    agents, settings = _worker.worker_agents(), _worker.worker_settings()
    reviewer = _review.review_agent() if _config.REVIEW else None
    tried, skipped, results = set(), {}, []
    quit_retried = set()  # at most one quit round per task, even across a parked run's restart
    # T-325: task id -> the history file's size when its worker returned (its verdict). A later
    # scan lets a task back out of `tried` if it's ready with something new since then.
    ended = {}
    breaks, broken = [], set()  # this run's breakdowns (their info), and the epics they ran on
    bheld = {}  # shared mode: epic id -> the other dispatcher's breakdown claim last reported
    dheld = {}  # task id -> the other dispatcher's diagnosis claim last reported (T-373; local mode too, T-377)
    pheld = {}  # shared mode: task id -> the other clone a parked task is held on, last reported (T-526)
    cheld = {}  # shared mode: task id -> why it waits for a dependency's code, last reported (T-887)
    learns, learn_asked = [], set()  # this run's learn runs (their info), and the incidents they sent
    diags, diag_asked = [], set()  # this run's diagnoses (their info), and the blocks (diag_key) sent to one
    preps, prep_asked = [], set()  # this run's prep runs (their info), and the (step, id, brief digest) they saw stale
    finishes = []  # this run's epic-finish jobs ({"epic", "cost"})
    fattempt = {}  # epic id -> finish_sig() of its last finish try this run: retried once the world moves
    factive = set()  # epic ids with a finish in flight: a `finish` job queued or running, or a landing task's resolver
    flock = threading.Lock()  # add-if-absent claims on factive: one finish per epic at a time
    first_ready = None  # ids ready at the run's first scan; a launch of any other says it was approved meanwhile

    def chooser_on(tier):
        """Whether runner.choose() picks the provider of a call of `tier`: two listed, no `cli` pin."""
        return len(_config.PROVIDERS) > 1 and not _config.TIER_SETTINGS.get(_config.difficulty(tier), {}).get("cli")

    def candidates(tier):
        """The providers a fresh call of `tier` may run on (T-860)."""
        return list(_config.PROVIDERS) if chooser_on(tier) else [_runner.resolve(tier).cli]

    providers = {cli for tier in _config.WORKER_TIERS for cli in candidates(tier)}
    # T-860: tid -> (provider, time.time() of the pick) of a worker that left the queue and has no
    # window reservation yet. choose() counts it as a running call, so parallel jobs spread out.
    picks, picks_lock = {}, threading.Lock()
    picked = {}  # tid -> the route the queue picked for its fresh worker, for one() to launch
    skip_said = set()  # providers whose skip a line of this run has named
    limited_until = {}  # task id -> reset time of a task the usage limit still holds (this scan)
    stopped = False
    reloading = False  # T-524: a standing loop whose code changed on disk: it drains, then exits STANDING_RELOAD
    paused = 0.0
    # T-630: the latest reset a finished task's hit was announced for. Apart from `paused`, which a scan's
    # probe also sets: a worker's mark is on disk before its result is handled, so the probe can be first.
    # Invariant: only claude_limit raises it, and a probe that finds the login free zeroes both.
    hit_said = 0.0
    probing = not args.dry_run and _runner.available() and _limits.enabled()  # the 5-hour window, read before and after
    # T-552: while the API can't be reached, nothing that calls it launches (see OFFLINE). `outage`:
    # {"text": what failed, "next": epoch time of the next probe}, else None; only the main loop sets
    # it, and job threads read it before each call. `backoff`: the last wait between probes, seconds;
    # kept past a probe that answers, so a call that still fails waits longer, and 0 again once a
    # task's call reached the API (it cost something).
    outage, backoff = None, 0.0

    codex_retry, codex_reset, codex_attempts = 0.0, 0.0, 0
    codex_waiting = set()
    claude_waiting = set()  # like codex_waiting: what the Claude usage limit keeps from launching (this scan)
    unavailable_windows = set()
    cap_waits = {}

    def pending_row(t):
        return _usage_limit.limited_row(t) if _tasks.limited(t) else carried_row(t)

    def task_route(t, row=None):
        tier = (row or {}).get("tier")
        if tier not in _config.WORKER_TIERS:
            tier = t["tier"]
        if (row or {}).get("step") == "review":
            saved = row.get("review_route")
            return _runner.Route(saved["cli"], saved.get("model")) if saved else _runner.resolve(_review.reviewer_tier(tier))
        return carry_route(t, tier)

    def carry_route(t, tier):
        """The route of a round that carries on the task's work at `tier`: its last worker's (T-860)."""
        return _worker.kept_route(t, tier, agents) or _worker.worker_route(tier, agents, t)

    def launch_clis(t, free=False):
        """The providers the next launch of `t` may run on (T-860). A launch that carries on its
        last run (an answer, a restart after a usage limit or an outage) keeps that run's provider,
        unless dispatch holds it and the step may move (move_clis(), T-861). A review that never
        started picks its own, and a fresh worker picks at launch."""
        row = pending_row(t)
        moves = move_clis(t, row, free)
        if moves:
            return moves
        if row and row.get("step") == "review" and not row.get("review_route"):
            tier = row.get("tier") if row.get("tier") in _config.WORKER_TIERS else t["tier"]
            return candidates(_review.reviewer_tier(tier))
        if row or t.get("answered"):
            return [task_route(t, row).cli]
        return candidates(t["tier"])

    def limited_provider(t):
        row = _usage_limit.limited_row(t)
        provider = (row or {}).get("cli", "claude")
        if row and t["tier"] in _config.WORKER_TIERS and task_route(t, row).cli != provider:
            return None
        return provider

    def codex_backoff(text):
        nonlocal codex_retry, codex_attempts
        if codex_retry > time.time():
            return
        codex_attempts += 1
        delay = min(_limits.OUTAGE_MAX, max(args.interval, 1) * 2 ** min(codex_attempts - 1, 10))
        codex_retry = time.time() + delay
        print(f"  outage   Codex: {text}; retry at {_limits.clock(codex_retry)}", flush=True)

    def back_off():
        """The next wait before a probe: one --interval (at least 1s), then twice the last, up to OUTAGE_MAX."""
        nonlocal backoff
        backoff = min(_limits.OUTAGE_MAX, backoff * 2 if backoff else max(args.interval, 1))
        return backoff

    def trip(text):
        """A call couldn't reach the API: launch nothing more until a probe answers. Calls that
        fail together while it's paused don't lengthen the wait. Main loop only."""
        nonlocal outage
        if outage:
            return
        outage = {"text": str(text)[:200], "next": time.time() + back_off()}
        print(f"  outage   couldn't reach the API ({outage['text']}): nothing launches until a probe gets an "
              f"answer (the next at {time.strftime('%H:%M:%S', time.localtime(outage['next']))}); running "
              "work finishes, and a task the outage stopped goes back to ready", flush=True)

    def closed_hold(t):
        """T-542: for a round about to spend money: ("blocked", why) when a human has closed the
        task (done or dropped on disk) since launch, else None. Invariant: the same on-disk status
        the landing step reads (T-507); the round's blocked verdict then reaches that step, which
        writes no status and records the `closed_while_running` row, so the run ends the same way."""
        now = _tasks.load(_config.ITEMS).get(t["id"]) or {}
        if now.get("status") in ("done", "dropped"):
            return "blocked", f"a human closed it as {now['status']}: no further round started"
        return None

    def held_state(cli):
        """(kind, why, reset) while dispatch holds provider `cli`, else None (T-860). `kind` is
        "window", "limited" or OFFLINE. Every check of a held provider asks this one function:
        the queue scan, each launch and the chooser."""
        now = time.time()
        if cli in unavailable_windows:
            return "window", f"{cli} reports no verified usage window", None
        if cli == "codex":
            if codex_reset > now:
                return "limited", "held by the Codex usage limit", codex_reset
            if codex_retry > now or codex_attempts >= 4:
                return OFFLINE, "held by the Codex API outage", None
            return None
        if outage is not None:
            return OFFLINE, f"held back: dispatch can't reach the API ({outage['text']})", None
        if paused > now:
            return "limited", "held by the Claude usage limit", paused
        return None

    def held_map():
        """{provider: why} of each listed provider that dispatch holds now, for runner.choose()."""
        return {cli: state[1] for cli in _config.PROVIDERS if (state := held_state(cli))}

    def provider_hold(info, route):
        state = held_state(route.cli)
        if state is None:
            return None
        kind, why, reset = state
        if kind == "window":
            return "blocked", why
        if kind == "limited":
            info.update(limited={"cli": route.cli, "held": True, "resets_at": reset,
                                 "text": "Codex usage limit" if route.cli == "codex" else "Claude usage limit"},
                        resets_at=reset)
        else:
            info["offline"] = ({"cli": "codex", "text": "Codex is waiting to retry", "held": True}
                               if route.cli == "codex" else {"text": outage["text"], "held": True})
        return kind, why

    def free_now(cli, name):
        """Whether a call on `cli` may launch now: neither held nor at its cap. A Codex wait is
        noted under `name`, so the loop polls again soon. A Claude usage-limit wait is noted too.
        --drain waits out a limit only for what is noted, so every launch must ask here first."""
        if cli in unavailable_windows:
            return False
        st = pstate(cli)
        if not st["ok"]:
            cap_waits[cli] = st
            return False
        state = held_state(cli)
        if state and cli == "codex" and codex_attempts < 4:
            codex_waiting.add(name)
        if cli == "claude" and paused > time.time():  # an outage can hide the limit in `state`
            claude_waiting.add(name)
        return state is None

    def tier_ready(tier, name):
        """Whether a fresh call of `tier` has a provider free now (T-860): one free candidate is enough."""
        return any([free_now(cli, name) for cli in candidates(tier)])

    def tier_state(tier):
        """pstate() of the candidate of `tier` with the most left under its cap."""
        return max((pstate(cli) for cli in candidates(tier)), key=lambda st: st["left"])

    def held_hold(info, tier):
        """For a fresh call of `tier` with no free candidate: provider_hold() of the first held one.
        None while a candidate is free."""
        clis = candidates(tier)
        if any(held_state(cli) is None for cli in clis):
            return None
        return provider_hold(info, _runner.provider_route(clis[0], _config.difficulty(tier)))

    def say_skipped(skipped):
        """One line per run for each listed provider the chooser skips, with its reason."""
        for cli, why in (skipped or {}).items():
            if cli not in skip_said:
                skip_said.add(cli)
                print(f"  {cli} skipped: {why}", flush=True)

    def drop_pick(tid):
        """The job of `tid` ended, or never started: its pick no longer counts as running."""
        with picks_lock:
            picks.pop(tid, None)
        picked.pop(tid, None)

    def pending_picks():
        """{provider: kinds} of the workers picked but not yet reserved, for runner.choose()."""
        rows = [r for r in _history.read() if r.get("event") == "window_call"]
        out = {}
        with picks_lock:
            for tid, (cli, at) in list(picks.items()):
                if any(r.get("task") == tid and (r.get("started") or 0) >= at for r in rows):
                    del picks[tid]  # its reservation counts it from now on
                else:
                    out.setdefault(cli, []).append("worker")
        return out

    def pick_worker(t, tier, avoid=None):
        """The route of a fresh worker of `t` at `tier`, picked once by the chooser (T-860), or None
        when no provider can take it. The pick counts as a running call from now on. `avoid` maps
        more providers to why they are held, as for a move (T-861)."""
        if not chooser_on(tier):
            return _worker.worker_route(tier, agents, t)
        try:
            choice = _worker.chosen_route(tier, agents, t, args, held={**held_map(), **(avoid or {})},
                                          pending=pending_picks())
        except _runner.NoProvider as err:
            say_skipped(err.reasons)
            return None
        say_skipped(choice.skipped)
        with picks_lock:
            picks[t["id"]] = (choice.route.cli, time.time())
        return choice.route

    # T-861: a usage limit, an outage or a spent cap parks its task as before. While dispatch holds
    # the provider that its parked step would carry on with, a scan may move the step to another free
    # candidate. The restart is resume_limited()'s: the branch, worktree, commits and round stay, and
    # a fresh worker gets the saved task context, as a session can't move between providers. A
    # review chooses its reviewer again. Invariants: a held provider is never a target, so a task
    # can't loop between two held ones; with none free it waits as before and goes to the first
    # provider that comes free; a `cli` pin or a single provider never moves; a move uses up no
    # round, no attempt and no --max launch.
    def held_carry(t, row, free=False):
        """(provider, why) while dispatch holds the provider that the parked step `row` of `t`
        carries on with (task_route()), else None. The task's `limited:` mark holds it too while its
        reset is ahead: a new run hasn't seen the limit. With `free`, a probe found Claude free."""
        if not row:
            return None
        cli = task_route(t, row).cli
        state = held_state(cli)
        if state:
            return cli, state[1]
        lim = _tasks.limited(t)
        if (lim and lim[0] > time.time() and row.get("cli", "claude") == cli
                and not (free and cli == "claude")):
            return cli, f"held by its usage limit until {_limits.clock(lim[0])}"
        return None

    def step_tier(t, row):
        """The tier whose candidates may run the parked step `row`: a review's is the reviewer's."""
        tier = row.get("tier") if row.get("tier") in _config.WORKER_TIERS else t["tier"]
        return _review.reviewer_tier(tier) if row.get("step") == "review" else tier

    def move_clis(t, row=None, free=False):
        """The free providers that the parked step of `t` may move to now, or [] when it stays:
        its provider isn't held, the chooser is off for its tier, or no other candidate is free."""
        row = pending_row(t) if row is None else row
        held = held_carry(t, row, free)
        if not held or not chooser_on(step_tier(t, row)):
            return []
        return [cli for cli in candidates(step_tier(t, row))
                if cli != held[0] and held_state(cli) is None and pstate(cli)["ok"]]

    def pick_move(t, free=False):
        """The move of the parked step of `t` that this launch makes: {"from", "to", "why",
        "avoid", "review", "route"}. None when it doesn't move; False when it may only move and
        the chooser found no provider. A worker's route is the chooser's pick; a review's is
        None, as its reviewer picks when the review starts, with the stopped provider avoided."""
        row = pending_row(t)
        clis = move_clis(t, row, free)
        if not clis:
            return None
        stopped, why = held_carry(t, row, free)
        move = {"from": stopped, "why": why, "avoid": {stopped: why}, "review": row.get("step") == "review"}
        if move["review"]:
            return dict(move, route=None, to=" or ".join(clis))
        route = pick_worker(t, step_tier(t, row), avoid=move["avoid"])
        return dict(move, route=route, to=route.cli) if route else False

    def claude_limit(reset):
        """Launch nothing on Claude before `reset`, and say so once for each later reset. Main loop only."""
        nonlocal paused, hit_said
        paused = max(paused, reset)
        if reset > hit_said:
            hit_said = reset
            print(f"  limit    the usage limit is hit: nothing launches before "
                  f"{_limits.clock(paused)}" + ("; --watch waits for it" if args.watch else
                                                "; the drain waits for it" if args.drain else
                                                "; running workers finish"), flush=True)

    def helper_interrupted(info):
        nonlocal codex_reset
        offline = info.get("offline")
        limit = info.get("limited")
        if limit and limit.get("cli") == "codex":
            reset = limit.get("resets_at")
            if reset and reset > time.time():
                codex_reset = max(codex_reset, reset)
            else:
                codex_backoff(limit["text"])
            return True
        if limit and limit.get("cli") == "claude" and limit.get("resets_at"):
            if not limit.get("held"):  # a call the pause held back says nothing new about the limit
                claude_limit(limit["resets_at"])
            return True
        if isinstance(offline, dict) and offline.get("cli") == "codex":
            codex_backoff(offline["text"])
            return True
        if offline:
            trip(offline.get("text") if isinstance(offline, dict) else offline)
            return True
        return False

    def helper_warning(info, text):
        """Put the usage limit or outage that a helper's failure `text` names in `info`. May probe."""
        stop = _grade.stop_of(text)
        if stop and stop["kind"] == "offline":
            info["offline"] = {"cli": stop["cli"], "text": text}
        elif stop and stop["kind"] == "limited":
            info["limited"] = {"cli": stop["cli"], "text": text, "resets_at": stop["resets_at"]}
            if stop["cli"] == "claude":  # as a worker's limit: a reset the message doesn't give is looked up
                info["limited"]["resets_at"] = _limits.resets_at(info["limited"])
        elif _limits.unreachable_text(text):
            info["offline"] = text
        return bool(info.get("offline") or info.get("limited"))

    def pstate(provider=None, *, pending=False):
        # The runner reserves points before each call. The scheduler can queue jobs while a call runs.
        states = [_budget.cap_state(p, args.budget, pending=pending) for p in (providers if provider is None else [provider])]
        return max(states, key=lambda state: state["left"])
    NO_TOUCHES = "(none declared)"
    every_touch = {k for c in _config.COMPANIONS for k in c["touches"]}

    def parked_limited(now):
        """A task is parked `blocked` with a `limited:` mark whose reset is still ahead."""
        for t in _tasks.load(_config.ITEMS).values():
            lim = _tasks.limited(t)
            if (lim and lim[0] > now and limited_provider(t) == "claude"
                    and not _claims.parked_elsewhere(t)):  # one held elsewhere isn't ours to resume
                return True
        return False

    def readied(tasks):
        """T-325: take out of `tried` each task that finished this run and is ready again with
        something new since its verdict: an `answered:` mark (every launch drops it) or a `status`
        or `approved` history row written after it (a human moved it back). It may still wait on
        a dependency (a blocked run files one) like any ready task. Its verdict is used up when
        it's taken for launch, so one that comes back with nothing new, or whose relaunch fails
        before its worker starts, stays out."""
        back = [i for i in ended if i in tried and (tasks.get(i) or {}).get("status") == "ready"]
        rows = history_since(min(ended[i] for i in back)) if any(not tasks[i].get("answered") for i in back) else []
        for tid in back:
            if tasks[tid].get("answered") or any(
                    r.get("task") == tid and r.get("event") in ("status", "approved") and off >= ended[tid]
                    for off, r in rows):
                tried.discard(tid)

    def eligible(tasks, limit_free=False):
        epics.update(_tasks.load(_config.EPICS))  # another run or session may have closed one
        apr = _gitops.approvals()  # shared mode (verified now, after the scan's sync) or [signing]; None otherwise
        now = time.time()
        for t in sorted(tasks.values(), key=lambda t: _priority.sort_key(t, tasks)):
            lim = _tasks.limited(t)  # blocked by the usage limit: back in once it has reset
            if (t["id"] in tried or (t["status"] != "ready" and not lim)
                    or (ids and t["id"] not in ids) or (args.tier and t["tier"] != args.tier)
                    or (args.epic and t.get("epic") != args.epic)):
                continue
            if not _tasks.deps_done(t, tasks):
                # T-887: shared mode, every dependency done but this clone lacks one's landed code.
                # A human pulls it; dispatch never fetches or merges code itself.
                why = _tasks.code_hold(t, tasks)
                if why and cheld.get(t["id"]) != why:  # once per hold, not per scan
                    print(f"  held     {t['id']}  {why}", flush=True)
                cheld[t["id"]] = why
                continue
            cheld.pop(t["id"], None)
            who = _claims.parked_elsewhere(t)
            if who:  # T-526: parked or asked on another clone, which keeps what its resume needs
                why = _claims.held_text(t, who)
                if pheld.get(t["id"]) != who:  # once per holder, not per scan
                    pheld[t["id"]] = who
                    print(f"  held     {t['id']}  {why}", flush=True)
                skipped[t["id"]] = why  # not in limited_until: it neither keeps --drain waiting nor counts as ours
                continue
            if lim and lim[0] > now:
                provider = limited_provider(t)
                if provider and (not limit_free or provider != "claude") and not move_clis(t, None, limit_free):
                    limited_until[t["id"]] = lim[0]
                    skipped[t["id"]] = (f"limited until {_limits.clock(lim[0])}: the usage limit stopped "
                                        f"{_usage_limit.limit_step_text(lim[1])}; a dispatch at or after then resumes it")
                    continue
            skipped.pop(t["id"], None)
            if t.get("tier") == "human":
                continue
            if t.get("tier") not in _config.WORKER_TIERS:
                skipped[t["id"]] = f"unknown worker tier {t.get('tier')!r}. Use one of {_config.WORKER_TIERS}"
                continue
            why = apr.problem(t) if apr else None
            if why:
                skipped[t["id"]] = f"approval doesn't verify: {why}"
                continue
            why = _tasks.approval_of(t, tasks)[2] if _tasks.is_auto(t) else None
            if why:
                skipped[t["id"]] = f"its auto approval doesn't hold: {why}"
                continue
            bad = _concepts.touch_problems(t)
            if bad:  # e.g. path::fn, which [[protect]] and the other path rules wouldn't match
                skipped[t["id"]] = f"touches: {bad[0]}"
                continue
            nested = _nested.nested_problem(t, links)
            if nested:
                skipped[t["id"]] = nested
                continue
            missing = [c for c in _config.COMPANIONS if _nested.companion_touch(t, c) and not _nested.has_checkout(c)]
            if missing:
                skipped[t["id"]] = (f"touches {missing[0]['name']} but there's no checkout at "
                                    f"{missing[0]['path']}: clone the repo there")
                continue
            # its epic's brief must be approved: proposed, or (shared mode) open with no signed approval that verifies, stamped or not
            why = _tasks.epic_problem(_tasks.epic_of(t, epics), apr)
            if why:
                skipped[t["id"]] = why
                continue
            if t.get("epic") and epics.get(t["epic"], {}).get("status") != "open":
                skipped[t["id"]] = f"epic {t['epic']} isn't open"
                continue
            yield t

    def to_break(tasks):
        """Epics to break down now (breakdown_candidates): none with --ids or --tier, only the
        --epic one with --epic, and each at most once a run."""
        if ids or args.tier:
            return []
        epics.update(_tasks.load(_config.EPICS))
        out = []
        for e in _breakdown.breakdown_candidates(tasks, epics, _gitops.approvals()):
            if e["id"] in broken or (args.epic and e["id"] != args.epic):
                continue
            held = _claims.breakdown_claim(e) if _config.SHARED else None
            if held:  # shared mode: another dispatcher is breaking it down now
                if bheld.get(e["id"]) != held:  # once per claim, not per scan
                    bheld[e["id"]] = held
                    print(f"  claimed  breakdown {e['id']}  another dispatcher holds it ({_claims.claim_holder(held)}); "
                          "not started", flush=True)
                continue
            out.append(e)
        return out

    def break_down(e, mine=None):
        """A pool job: one breakdown of e. Files nothing if the epic got tasks meanwhile, or (shared
        mode) if this dispatcher's claim on it, `mine`, is gone. The claim goes when it ends."""
        eid = e["id"]

        def gate():
            if any(t.get("epic") == eid for t in _tasks.load(_config.ITEMS).values()):
                return f"{eid} got tasks while the breakdown ran; nothing filed (`ergon breakdown {eid}` adds more)"
            if mine and _tasks.load(_config.EPICS).get(eid, {}).get(_claims.BREAKDOWN_CLAIM) != mine:
                return f"this dispatcher's breakdown claim on {eid} is gone; nothing filed"
            return None
        try:
            info = _breakdown.run_breakdown(e, args, by="dispatch", gate=gate, sync=(lambda: _claims.sync_state()) if claims else None,
                                            held=held_map())
            _breakdown.print_breakdown(info)
        finally:
            if mine:  # filed, blocked or crashed: the claim goes, so a failed run doesn't hold the epic
                try:
                    with _gitops.state_lock("dispatch"):
                        _claims.release_breakdown(eid, mine)
                except Exception as err:  # noqa: BLE001 - it lapses at its deadline anyway
                    _claims.say_sync(f"couldn't release the breakdown claim on {eid} ({err}); it lapses at its deadline")
        if claims and (info["filed"] or mine):
            failed = _claims.sync_state()
            if failed:
                _claims.say_sync(f"breakdown {eid} not pushed yet ({failed}); the next sync pushes it")
        return info

    live, live_lock = {}, threading.Lock()  # running task id -> what its calls have cost so far
    def slot(fn, *a):
        """Pass the dispatch cap to every call in this pool job."""
        token = _budget.dispatch_args.set(args)
        try:
            return fn(*a)
        finally:
            _budget.dispatch_args.reset(token)
    standing = getattr(args, "standing_role", None) == "loop"  # the loop a standing dispatch runs (T-332)
    mode = "standing" if standing else "watch" if args.watch else "plain"
    # T-524: the code this run loaded, to tell when the package changes on disk under it. A standing loop
    # takes the fingerprint its supervisor handed it (see standing.py); the env var never reaches a worker
    handed = os.environ.pop(_standing.CODE_ENV, None)
    loaded = None if args.dry_run else handed if standing and handed else _standing.code_fingerprint()
    code_changed = None  # when a scan first saw it changed; status.json and --status say so
    status_now = {"state": "running"}  # what dispatch/status.json says: state, and why/until when not running
    started_at, last_scan = time.time(), None

    def spend_by_kind():
        """This run's spend by kind, USD. A running task's calls so far count as workers until it
        ends; then its reviews move to `reviews`."""
        with live_lock:
            rev = sum(r[3].get("review_cost", 0) for r in results)
            return {"workers": sum(r[3].get("cost", 0) for r in results) - rev + sum(live.values())
                    + sum(f.get("cost", 0) for f in finishes),
                    "reviews": rev, "breakdowns": sum(b.get("cost", 0) for b in breaks),
                    "learn": sum(x.get("cost", 0) for x in learns), "prep": sum(x.get("cost", 0) for x in preps),
                    "diagnose": sum(x.get("cost", 0) for x in diags)}

    def put_state(state=None, **fields):
        """Rewrite <state>/runs/dispatch/status.json (T-330): `state` and its why/until replace the last
        ones; with no state it is a heartbeat that keeps them. Never call it holding live_lock."""
        if args.dry_run:
            return
        if state:
            status_now.clear()
            status_now.update(state=state, **fields)
        spend = {k: round(v, 4) for k, v in spend_by_kind().items()}
        st = pstate(pending=True)
        _status.write_status({"pid": os.getpid(), "started": started_at, "mode": mode, "interval": args.interval,
                      "beat": time.time(), "last_scan": last_scan, **status_now, "spend": spend,
                      "spent": round(sum(spend.values()), 4),
                      "cap_left": None if st["off"] else round(st["left"], 4),
                      "cap_points": "off" if st["off"] else st["cap"],
                      **({"code_changed": code_changed} if code_changed else {}),
                      **({"supervisor": os.getppid(), "restarts": args.standing_restarts} if standing else {})})
    line = _landing.LandingLine()  # the order finished tasks merge a moved base in and land (T-209)

    def learn_due():
        """`learn = true` and an uncited incident that neither an earlier learn run nor this
        dispatch run has sent yet (so a reply that keeps failing isn't asked again every scan)."""
        if not _config.LEARN or args.dry_run:
            return False
        return any(i not in learn_asked for i in _learn.pending()[1])

    def learn_job():
        """One `ergon learn` run under the rolling provider cap. Never raises."""
        budget = args.budget
        sent = set(_learn.pending()[1])
        learn_asked.update(sent)
        info = {"asked": [], "filed": [], "joined": {}, "skipped": [], "refused": [], "dropped": [],
                "cost": 0, "ok": False, "warning": None, "record": None}
        st = tier_state(_config.HELPERS["learn"])
        if not st["ok"]:
            print("  learn    skipped: " + _budget.cap_line(st), flush=True)
            return info
        try:
            info = _learn.run(model=None, budget=budget, by="dispatch")
        except SystemExit as err:  # the claude call failed: a warning, never a reason to stop
            info["warning"] = str(err)
            print(f"  warning: {err}", file=sys.stderr, flush=True)
            if helper_warning(info, str(err)):
                learn_asked.difference_update(sent)
            return info
        except Exception as err:  # noqa: BLE001 - learn never takes dispatch down
            info["warning"] = f"learn crashed: {err}"
            print(f"  warning: learn crashed: {err}", file=sys.stderr, flush=True)
            return info
        if info["asked"]:
            _learn.report(info, indent="  ")
        if claims and (info["filed"] or info["joined"]):
            failed = _claims.sync_state()
            if failed:
                _claims.say_sync(f"learn's proposals not pushed yet ({failed}); the next sync pushes them")
        return info

    def diag_key(tid, row):
        """A block, as diag_asked holds it: the task and the blocked row's id (or `at`, for a row with none)."""
        return tid, row.get("id") or row.get("at"), row.get("_stage")  # T-614: each base-red stage once a run

    def diagnose_due(tasks):
        """[(task, its newest blocked row)] to diagnose now, by ID (T-337): `diagnose = true`, a blocked
        task within --ids, --tier and --epic whose newest block diagnose.refusal() accepts (not a
        usage-limit park, not a question, not diagnosed yet: a `diagnosed` row names it, so a block is
        diagnosed once across restarts), whose block isn't a second Ctrl-C's, and which no diagnosis of
        this run was sent yet (one that failed is tried again by the next run, not every scan)."""
        if not _config.DIAGNOSE:
            return []
        out = []
        for t in sorted(tasks.values(), key=lambda t: _priority.sort_key(t, tasks)):
            if (t.get("status") != "blocked" or (ids and t["id"] not in ids)
                    or (args.tier and t["tier"] != args.tier) or (args.epic and t.get("epic") != args.epic)):
                continue
            red = _diagnose.base_red_stage(t, tasks)
            if red:  # T-614: the clean base explains it; a system step, never an agent, settles it
                row = dict(red[0], _stage=red[2])
                if red[2] not in ("wait", "settle") or diag_key(t["id"], row) in diag_asked:
                    continue
            else:
                why, row = _diagnose.refusal(t, t["id"])
                if why or "killed by a second Ctrl-C" in str(row.get("reason") or "") \
                        or diag_key(t["id"], row) in diag_asked:
                    continue
            held = _claims.diagnose_claim(t)
            if held:  # another dispatcher (another clone, or another dispatch here) is diagnosing it now (T-373, T-377)
                if dheld.get(t["id"]) != held:  # once per claim, not per scan
                    dheld[t["id"]] = held
                    print(f"  claimed  diagnose {t['id']}  another dispatcher holds it ({_claims.claim_holder(held)}); "
                          "not started", flush=True)
                continue
            out.append((t, row))
        return out

    def diagnose_job(t, row, mine=None):
        """One diagnosis of task t's block `row`, holding this dispatcher's claim `mine` on it in shared
        mode, which goes when it ends, however it ends (T-373). Never raises."""
        try:
            info = diagnose_call(t, row)
        finally:
            if mine:
                try:
                    with _gitops.state_lock("dispatch"):
                        _claims.release_diagnosis(t["id"], mine)
                except Exception as err:  # noqa: BLE001 - it lapses at its deadline anyway
                    _claims.say_sync(f"couldn't release the diagnosis claim on {t['id']} ({err}); it lapses at its deadline")
        if claims and (info["ok"] or mine):
            failed = _claims.sync_state()
            if failed:
                _claims.say_sync(f"diagnosis of {t['id']} not pushed yet ({failed}); the next sync pushes it")
        return info

    def diagnose_call(t, row):
        """One diagnosis of task t's block `row` (diagnose.run), its call capped at --budget and at
        what's left of the caps. Never raises. A cap spent before it starts takes the block out of
        diag_asked, so the next scan that can run it does."""
        info = {"id": t["id"], "ok": False, "cost": 0}
        if row.get("_stage"):  # T-614: a base-red block, no agent and no cost
            try:
                step = _diagnose.base_red_step(t, {k: v for k, v in row.items() if k != "_stage"}, row["_stage"])
            except Exception as err:  # noqa: BLE001 - never takes dispatch down; the next run tries again
                print(f"  warning: base-red step of {t['id']} crashed: {err}", file=sys.stderr, flush=True)
                return info
            if step:
                info["ok"] = True
                print(f"  {'waiting' if step['step'] == 'wait' else 'settled'}  {t['id']}  {step['text']}", flush=True)
            return info
        budget = args.budget
        st = tier_state(_config.HELPERS["diagnose"])
        if not st["ok"]:
            print(f"  diagnose {t['id']}  held: " + _budget.cap_line(st), flush=True)
            with live_lock:
                diag_asked.discard(diag_key(t["id"], row))
            return info
        try:
            got = _diagnose.run(t, row, argparse.Namespace(
                budget=budget, timeout=args.timeout, budget_total=args.budget_total,
                budget_pct=args.budget_pct, watch=args.watch, standing_role=getattr(args, "standing_role", None),
                held=held_map(),
            ))
        except Exception as err:  # noqa: BLE001 - run() never raises; a diagnosis never takes dispatch down
            print(f"  warning: diagnose {t['id']} crashed: {err}", file=sys.stderr, flush=True)
            return info
        info.update(got, id=t["id"])
        if got.get("offline") or (got.get("limited") or {}).get("cli") == "codex" \
                or _limits.unreachable_text(got.get("reason")):
            # an API outage, not a failed diagnosis: this run diagnoses the block again once a probe answers (T-552)
            if not (got.get("offline") or got.get("limited")):
                info["offline"] = got["reason"]
            with live_lock:
                diag_asked.discard(diag_key(t["id"], row))
        if not got["ok"]:
            print(f"  diagnose {t['id']}  failed: {got['reason']}  {_limits.text(got.get('use'))}  (log {got['log']})", flush=True)
        else:
            print(f"  diagnosed {t['id']}  {got['diagnosis']}  {_limits.text(got.get('use'))}", flush=True)
            if got.get("step"):
                print(f"           next: {got['step']['text']}", flush=True)
            elif got["next"] == "none":
                print(f"           next: none ({got['warning']})", flush=True)
        return info

    def prep_text(stale):
        """Each step's stale items, the first 8 of a step by ID and the rest as a count."""
        return "; ".join(f"{s} on {' '.join(got[:8])}" + (f" and {len(got) - 8} more" if len(got) > 8 else "")
                         for s, got in stale.items() if got)

    def prep_keys():
        """(step, id, brief digest) for each item a prep step that is on calls stale."""
        items = {**_tasks.load(_config.ITEMS), **_tasks.load(_config.EPICS)}
        return {(s, i, _tasks.brief_digest(items[i]) if i in items else None)
                for s, got in _prep.due().items() for i in (got or ())}

    def prep_due():
        """`prep` in .ergon/config.toml lists a step, and that step calls stale an item whose brief no
        prep job of this run has seen stale yet (so a step whose reply keeps failing isn't asked
        again every scan; editing the brief changes its digest, and it is asked again)."""
        if not _config.PREP or args.dry_run:
            return False
        return bool(prep_keys() - prep_asked)

    def prep_job():
        """One `ergon prep` run under the rolling provider cap. Never raises."""
        info = {"steps": {}, "skipped": {}, "cost": 0, "warnings": []}
        asked = set(prep_asked)  # one prep job at a time (prep_due's caller checks), so no other writer
        try:
            stale = _prep.due()
            prep_asked.update(prep_keys())
        except Exception as err:  # noqa: BLE001 - prep never takes dispatch down
            info["warnings"].append(f"prep crashed: {err}")
            print(f"  warning: prep crashed: {err}", file=sys.stderr, flush=True)
            return info
        st = pstate()
        if not st["ok"]:
            print("  prep     skipped: " + _budget.cap_line(st), flush=True)
            return info
        print("  prep     " + prep_text(stale), flush=True)
        try:
            info = _prep.run(budget=args.budget, allowed=lambda route: provider_hold({}, route) is None)
        except Exception as err:  # noqa: BLE001 - a step's SystemExit is already a warning in prep.run
            info["warnings"].append(f"prep crashed: {err}")
            print(f"  warning: prep crashed: {err}", file=sys.stderr, flush=True)
            return info
        try:  # what is still stale after the run (a failed step, or a brief fill just wrote) waits for an edit
            prep_asked.update(prep_keys())
        except Exception:  # noqa: BLE001 - the next scan reads it again
            pass
        if any(helper_warning(info, warning) for warning in info["warnings"]):
            prep_asked.intersection_update(asked)
        waiting_steps = {step for step, why in info["skipped"].items() if why == "waiting for the provider"}
        prep_asked.difference_update(key for key in set(prep_asked) - asked if key[0] in waiting_steps)
        wrote = {s: sorted(i.get("wrote") or {}) for s, i in info["steps"].items()}
        print("  prepped  " + ("; ".join(f"{s} wrote {' '.join(w) or 'nothing'}" for s, w in wrote.items())
                               or "nothing") + f"  {_limits.text(info.get('use'))}", flush=True)
        for w in info["warnings"]:
            print(f"  warning: prep: {w}", file=sys.stderr, flush=True)
        if claims and any(wrote.values()):
            failed = _claims.sync_state()
            if failed:
                _claims.say_sync(f"prep's writes not pushed yet ({failed}); the next sync pushes them")
        return info

    def round_stop(info, round_cost, rnd, kind="fix"):
        """Return why a further round cannot start, or an empty string."""
        if stops:
            return f"; no {kind} round: dispatch was interrupted"
        st = pstate(info.get("cli"), pending=False)
        if not st["ok"]:
            return f"; no {kind} round {rnd - 1}: {_budget.cap_line(st)}"
        return ""

    def fix_loop(t, tier, base, wt, branch, pubs, info, first=None, merged=None):
        """gate() the finished branch; on a red verify or a reviewer's `REVIEW: fail`, hand it back
        to a worker (fix_round) and gate again: up to verify_rounds and review_rounds times. A
        worker that ends `blocked — outside: <why>` on a verify round costs no round: verify reruns
        once as it is, and a second red blocks the task and files a human task with that reason. On
        a prove round it waives the red-on-base proof for the rest of this dispatch (info["prove_waived"]),
        noted in info["fixed"], also at no round's cost.
        Returns (verdict, reason). Folds every call's cost and FOUND lines, and the last worker's
        log and session, into info; info["rounds"] gets the earlier vetoes when a fix worker blocks.
        Worker runs are numbered on from info["rnd"] (after a conflict round, say), and what the
        rounds fixed is added to info["fixed"]. `first` = (failure, fixable) starts it at that
        failure instead of a gate() run: a red on dispatch's merge with a moved base (remerge),
        whose context `merged` (merged_text's) every fix prompt carries. Its verify fix rounds then
        count on from info["vfixes"], the dispatch's earlier ones, so they share verify_rounds."""
        kept, vetoes, rnd = _conflicts.kept_note(wt, branch, pubs), [], info.get("rnd", 1)
        vfixes, outside = (info.get("vfixes", 0) if first else 0), None
        if info.pop("limit_restart", None):  # T-527: the rounds the stopped run used count on (the stopped one once)
            vfixes, vetoes = info.get("vfixes", 0), list(info.get("vetoes") or [])
        vstart = vfixes
        on_merge = f" (red since dispatch merged {merged[1]} into {branch}; it was green alone)" if merged else ""
        repos = [None] + [c["path"] for c, _ in pubs]
        round_cost = info.get("round_cost", info.get("cost", 0))
        info.setdefault("review_cost", 0)

        def fix(failed, verify=None, n=None, kind="verify"):
            """One fix worker on the branch. Returns (verdict, reason); folds its cost, FOUND lines,
            log and session into info. A review round whose worker commits nothing blocks.
            Each failure it answers is counted per gate in info["gate_fails"], which lives as long
            as info (the whole dispatch, merge passes included); at PREMISE_AFTER failures of one
            gate, this round's prompt gets PREMISE_SECTION."""
            nonlocal rnd, round_cost
            closed = closed_hold(t)
            if closed:
                return closed
            gate_ =_fix_rounds.gate_name(failed, kind if verify else True)
            fails = info.setdefault("gate_fails", {})
            fails[gate_] = fails.get(gate_, 0) + 1
            premise = (_fix_rounds.PREMISE_SECTION.format(gate=gate_, count=fails[gate_])
                       if fails[gate_] >= _fix_rounds.PREMISE_AFTER else "")
            rnd += 1
            info["rnd"] = rnd
            # where a usage-limit stop (or an API outage) would park the task, and what the round was fixing
            info.update(step=f"verify {verify[0]}" if verify else f"fix {n}", kind=kind if verify else "review",
                        fixing=failed)
            route = carry_route(t, tier)
            held = provider_hold(info, route)
            if held:  # parks at this round, which restarts once a probe answers (T-552)
                return held
            try:
                tips = [_gitops.git("rev-parse", branch, cwd=r) for r in repos]
            except _gitops.GitError:
                tips = None
            v, w, finfo = _fix_rounds.fix_round(t, tier, base, wt, branch, pubs, args, agents, settings,
                                    info.get("session"), failed, rnd, verify, n, kind, route=route,
                                    merged=merged[0] if merged else "", premise=premise)
            round_cost = finfo.get("cost", 0)
            info["cost"] = info.get("cost", 0) + round_cost
            info["found"] = (info.get("found") or []) + (finfo.get("found") or [])
            info["policy"] = (info.get("policy") or []) + (finfo.get("policy") or [])
            info["evidence"] = (info.get("evidence") or []) + (finfo.get("evidence") or [])
            info["decided"] = (info.get("decided") or []) + (finfo.get("decided") or [])
            info.update(log=finfo["log"], session=finfo.get("session") or info.get("session"),
                        asked=finfo.get("asked"), questions=finfo.get("questions"),
                        stopped=finfo.get("stopped"), limited=finfo.get("limited"),
                        offline=finfo.get("offline"), cli=finfo.get("cli", "claude"))
            with live_lock:
                live[t["id"]] = info["cost"]
            if v == "blocked":
                info["round_cost"] = round_cost
                v, w = until_done(t, base, wt, branch, pubs, v, w, info, tier=tier, allow_quit=tier == t["tier"],
                                  extra=f"The round it stopped in was fixing:\n{failed}\n" + premise)
                rnd, round_cost = info["rnd"], info["round_cost"]
            # a check-and-report task's answer to a review is a new report, with nothing to commit (T-584)
            if v == "done" and tips is not None and not verify and not _fix_rounds.report_only(t):
                try:
                    if [_gitops.git("rev-parse", branch, cwd=r) for r in repos] == tips:
                        v, w = "blocked", f"worker said done but committed nothing on {branch} since the review"
                except _gitops.GitError:
                    pass
            return v, w

        # a review that moved (info["avoid"], T-861) runs again, and its reviewer avoids the stopped provider
        reviewed = bool(info.get("review_route") or info.get("avoid")) or (
            bool(reviewer) and (t["tier"] in _config.REVIEW or tier in _config.REVIEW))
        while True:
            if first:  # the pass on the merge already ran the gates
                (failed, fixable), rcost, first = first, 0, None
            else:
                # a pass after a fix round is a review round; the first pass is the original gate (T-507's)
                closed = closed_hold(t) if vfixes > vstart or vetoes else None
                if closed:
                    return closed
                saved = info.get("review_route")
                who = _review.reviewer_tier(tier)
                # T-860: with the chooser on, run_review() picks the reviewer when the review starts
                pick = reviewed and not saved and chooser_on(who)
                route = (_runner.Route(saved["cli"], saved.get("model")) if saved else
                         None if pick else _runner.resolve(who)) if reviewed else None
                held = provider_hold(info, route) if route else held_hold(info, who) if pick else None
                if held:  # no reviewer during an API outage: the gate runs again from the top later (T-552)
                    info.update(step="review", kind=None, fixing=None, vfixes=vfixes, vetoes=list(vetoes),
                                review_route=_runner.route_fields(route) if route else None)
                    return held
                try:
                    ev = _worker.copy_evidence(t, wt, info.get("evidence") or [], rnd) if info.get("evidence") else None
                    failed, rcost, fixable = _fix_rounds.gate(t, tier, base, wt, branch, pubs, args, reviewer, rnd, ev,
                                                  prove=not info.get("prove_waived"),
                                                  found=info.get("found") or [],
                                                  decided=info.get("decided") or [],
                                                  waived=info.get("prove_waived"),
                                                  others=info.get("other_side") or "", review_route=route,
                                                  review_held=lambda: {**held_map(), **(info.get("avoid") or {})})
                except (_gitops.GitError, _runner.Killed) as err:  # a killed gate gives no verdict: it blocks
                    failed, rcost, fixable = str(err), 0, False
            info["cost"] = info.get("cost", 0) + rcost
            info["review_cost"] += rcost
            round_cost += rcost
            info["round_cost"] = round_cost
            with live_lock:
                live[t["id"]] = info["cost"]
            if isinstance(fixable, dict):
                info["review_route"] = fixable.get("review_route") or info.get("review_route")
            else:
                info.pop("review_route", None)
            if isinstance(fixable, dict) and "limited" in fixable:  # the reviewer hit the usage limit: park, to review again
                info.update(limited=fixable["limited"], step="review", kind=None, fixing=None,
                            vfixes=vfixes, vetoes=list(vetoes))
                return "limited", failed
            if isinstance(fixable, dict):
                # the reviewer couldn't reach the API: no verdict on the branch, so park to review again (T-552, T-558)
                info.update(offline=fixable["offline"], step="review", kind=None, fixing=None,
                            vfixes=vfixes, vetoes=list(vetoes))
                return OFFLINE, failed
            if not failed:
                if vetoes or vfixes > vstart or outside:
                    info["fixed"] = "; ".join(x for x in (info.get("fixed"),
                        f"verify passed{' on the merge' if merged else ''} after {vfixes - vstart} fix round(s)"
                        if vfixes > vstart else "",
                        f"verify passed on rerun after the worker found the failure outside the branch: {outside}"
                        if outside else "",
                        f"review passed in round {len(vetoes) + 1}, after {len(vetoes)} fix round(s): "
                        + "; ".join(f"round {i}: {x}" for i, x in enumerate(vetoes, 1)) if vetoes else "") if x)
                return "done", ""
            if fixable == "verify" and outside:  # the rerun as it was is red too: the worker's reason goes to a human
                try:
                    layer, blog = _found.base_gate_log(t, failed, base)
                except (_gitops.GitError, OSError):
                    layer, blog = None, None
                except _runner.Killed as err:  # no verdict on the base: `asked` stays unset, so no task is filed
                    return "blocked", f"{err}. {kept}"
                info.update(asked=True, rounds=f" (verify still red on rerun: {failed})")
                if blog:  # red on the base too: a medium task can fix that
                    info["base_red"] = (layer, base, blog)
                elif layer:  # green there: flaky or environmental, a human gets both logs
                    info["base_green"] = f" Rerun on a clean {base}: green. Branch run: {failed}"
                return "blocked", f"{outside}. {kept}"
            if fixable in ("verify", "weaken", "prove", "harden", "evidence"):  # each uses up the same rounds
                stop = ""
                if vfixes >= _config.VERIFY_ROUNDS:
                    stop = f"; no verify fix rounds left (verify_rounds = {_config.VERIFY_ROUNDS})" if vfixes else ""
                else:
                    stop = round_stop(info, round_cost, rnd + 1)
                if stop or vfixes >= _config.VERIFY_ROUNDS:
                    return "blocked", f"{failed}{on_merge}{stop}. {kept}"
                v, w = fix(failed, (vfixes + 1, _config.VERIFY_ROUNDS), kind=fixable)
                if v in ("limited", OFFLINE):  # uses up no round: the task parks at this one
                    info["vfixes"] = vfixes + 1  # the restart's resumed round is this one; it counts once
                    return v, w
                if fixable == "verify" and v == "blocked" and w.lower().startswith("outside:"):
                    outside, info["asked"] = w, False
                    print(f"  verify   {t['id']}  worker says outside the branch ({w}): rerunning as is", flush=True)
                    continue
                if fixable == "prove" and v == "blocked" and w.lower().startswith("outside:"):
                    # no behaviour to test (docs, a refactor): waive the proof for this dispatch, say so in Notes
                    info["prove_waived"], info["asked"] = w, False
                    info["fixed"] = "; ".join(x for x in (info.get("fixed"),
                                                          f"red-on-base proof waived by the worker: {w}") if x)
                    _history.record("prove", t, ok=None, waived=w, round=rnd)
                    print(f"  prove    {t['id']}  waived by the worker ({w}); checking again without it", flush=True)
                    continue
                vfixes += 1
                info["vfixes"] = vfixes
                if v != "done":
                    info["rounds"] = f" (verify fix round {vfixes}, after: {failed}{on_merge})"
                    return ("asking" if v == "asking" else "blocked"), w
                continue
            stop = ""
            if fixable and len(vetoes) < _config.REVIEW_ROUNDS:
                stop = round_stop(info, round_cost, rnd + 1)
            elif fixable and _config.REVIEW_ROUNDS:
                stop = f"; no fix rounds left (review_rounds = {_config.REVIEW_ROUNDS})"
            if not fixable or stop or len(vetoes) >= _config.REVIEW_ROUNDS:
                return "blocked", f"{_fix_rounds.rounds_note(failed, vetoes, stop)}. {kept}"
            vetoes.append(failed)
            v, w = fix(failed, n=len(vetoes))
            if v in ("limited", OFFLINE):  # uses up no round: the task parks at this one
                info.update(vfixes=vfixes, vetoes=list(vetoes))  # vetoes holds this round: the resumed one
                return v, w
            if v != "done":
                info["rounds"] = (f" (fix round {len(vetoes)}, after "
                                  + "; ".join(f"round {i}: {x}" for i, x in enumerate(vetoes, 1)) + ")")
                return ("asking" if v == "asking" else "blocked"), w

    def conflict_stop(info, n):
        """Why conflict round n may not run, or ''."""
        if n > _config.CONFLICT_ROUNDS:
            return f"; no conflict rounds left (conflict_rounds = {_config.CONFLICT_ROUNDS})"
        return round_stop(info, info.get("round_cost", info.get("cost", 0)), n + 1, kind="conflict")

    def conflict_seen(t, info, found):
        """Record a `conflict` row per conflicted repo; returns the round that would resolve it."""
        n = len(info.get("conflicts") or []) + 1
        for s in found:
            _history.record("conflict", t, files=s["files"], base=s["base"], round=info.get("rnd", 1) + 1,
                            companion=s["c"]["name"] if s["c"] else None)
        return n

    def conflict_round(t, tier, base, wt, branch, pubs, info, found, n):
        """Hand the conflicts in `found` to a worker on the branch: its own session resumed if
        resume_choice() allows, else a fresh worker. Then check its merge (conflict_checks).
        Returns (verdict, reason); folds the call into info like a fix round."""
        closed = closed_hold(t)
        if closed:
            return closed
        kept, what = _conflicts.kept_note(wt, branch, pubs), "; ".join(s["reason"] for s in found)
        info["rnd"] = rnd = info.get("rnd", 1) + 1
        info.setdefault("conflicts", []).append(what)
        body, rounds, session = _conflicts.conflict_body(t, found, branch), _config.CONFLICT_ROUNDS, info.get("session")
        others = _conflicts.conflict_other_side(t, found)
        if others:  # the review after this round gets the same list
            info["other_side"] = "\n".join(x for x in (info.get("other_side"), others) if x)
        info.update(step=f"conflict {n}", kind="conflict", fixing=body)
        route = carry_route(t, tier)
        held = provider_hold(info, route)
        if held:  # parks at this round, which restarts once a probe answers; its merge gets the checks (T-552)
            info["conflict"] = _conflicts.conflict_context(found, n, body, info["conflicts"])
            return held
        resume, fresh_because = _fix_rounds.resume_choice(session, wt, task=t, route=route)
        tt = dict(t, tier=tier)
        if resume:
            _history.record("resumed", t, session=session, round=rnd, tier=tier, after="conflict")
            print(f"  conflict {t['id']}  round {n}/{rounds} ({what}): resumed {session}", flush=True)
            v, w, finfo = _worker.run_worker(tt, base, wt, branch, pubs, args, agents, settings, rnd=rnd, resume=session,
                                     prompt=_conflicts.CONFLICT_PROMPT.format(id=t["id"], n=n, rounds=rounds, body=body),
                                     route=route)
        else:
            if route.effort is None:
                _history.record("dispatched", t, tier=tier, **_runner.route_fields(route), base=base,
                                branch=branch, worktree=wt, companions=[c["name"] for c, _ in pubs],
                                round=rnd, fresh_because=fresh_because, after="conflict")
            print(f"  conflict {t['id']}  round {n}/{rounds} ({what}): fresh session ({fresh_because})", flush=True)
            v, w, finfo = _worker.run_worker(tt, base, wt, branch, pubs, args, agents, settings, rnd=rnd,
                                     lines=_conflicts.CONFLICT_LINES.format(n=n, rounds=rounds, body=body),
                                     after="conflict", fresh_because=fresh_because, route=route)
        info["round_cost"] = finfo.get("cost", 0)
        info["cost"] = info.get("cost", 0) + info["round_cost"]
        info["found"] = (info.get("found") or []) + (finfo.get("found") or [])
        info["policy"] = (info.get("policy") or []) + (finfo.get("policy") or [])
        info["evidence"] = (info.get("evidence") or []) + (finfo.get("evidence") or [])
        info["decided"] = (info.get("decided") or []) + (finfo.get("decided") or [])
        info.update(log=finfo["log"], session=finfo.get("session") or session,
                    asked=finfo.get("asked"), questions=finfo.get("questions"),
                    stopped=finfo.get("stopped"), limited=finfo.get("limited"),
                    offline=finfo.get("offline"), cli=finfo.get("cli", "claude"))
        with live_lock:
            live[t["id"]] = info["cost"]
        if v == "blocked":
            v, w = until_done(t, base, wt, branch, pubs, v, w, info, tier=tier, allow_quit=tier == t["tier"],
                              extra="The round it stopped in: the branch conflicts with its base, which moved "
                                    f"since the work started.\n\n{body}\n")
        if v in ("limited", OFFLINE):  # uses up no round: the task parks at this one
            # the restarted run's merge gets this round's checks (T-185)
            info["conflict"] = _conflicts.conflict_context(found, n, body, info["conflicts"])
            return v, w
        if v != "done":
            info["rounds"] = f" (conflict round {n}, after: {what})"
            if v == "asking":  # the answered run's merge gets this round's checks (T-110)
                info["conflict"] = _conflicts.conflict_context(found, n, body, info["conflicts"])
            return v, w
        try:
            failed = _conflicts.conflict_checks(found, branch)
            if not failed:  # a nested merge the worker didn't bump: the gates rerun on the bump
                _nested.bump_gitlinks(t, wt, branch, pubs)
        except _gitops.GitError as err:
            failed = str(err)
        if failed:
            info["asked"] = False
            return "blocked", f"{failed} (conflict round {n}, after: {what}). {kept}"
        info["fixed"] = "; ".join(x for x in (info.get("fixed"), _conflicts.resolved_note(found)) if x)
        print(f"  conflict {t['id']}  round {n}/{rounds}: merged; checking again", flush=True)
        return "done", ""

    def resolve(t, tier, base, wt, branch, pubs, info):
        """Before the state lock, on a branch whose gate passed: while it conflicts with its base
        (or a companion's trunk), a conflict round and then fix_loop again on the new tip, up to
        conflict_rounds in all. Returns (verdict, reason)."""
        kept = _conflicts.kept_note(wt, branch, pubs)
        while True:
            try:
                found = _conflicts.find_conflicts(base, wt, branch, pubs)
            except _gitops.GitError as err:
                return "blocked", f"{err}. {kept}"
            if not found:
                return "done", ""
            n = conflict_seen(t, info, found)
            stop = conflict_stop(info, n)
            if stop:
                return "blocked", (f"{_conflicts.conflict_note('; '.join(s['reason'] for s in found), info.get('conflicts'), stop)}"
                                   f". {kept}: merge by hand")
            line.step_out(t["id"])  # a worker runs: the line goes on without it
            v, w = conflict_round(t, tier, base, wt, branch, pubs, info, found, n)
            if v != "done":
                return v, w
            v, w = fix_loop(t, tier, base, wt, branch, pubs, info)
            if v != "done":
                return v, w

    def remerge(t, tier, base, wt, branch, pubs, info, moved):
        """One pass on a branch whose base (or a companion's trunk) moved and merges cleanly
        (`moved`, moved_bases'): merge each in (merge_base_in), then the done checks, the weakening
        check and the gates on the merge (merged_gates). A red goes to fix_loop, its verify fix
        rounds shared with the dispatch's. No pass past remerge_rounds. Returns (verdict, reason)."""
        kept = _conflicts.kept_note(wt, branch, pubs)
        n = info.get("remerges", 0) + 1
        if n > _config.REMERGE_ROUNDS:
            return "blocked", f"{_landing.moving_note(moved, n - 1)}. {kept}"
        info["remerges"] = n
        where = _landing.bases_text(moved)
        try:
            for s in moved:
                _landing.merge_base_in(t, s, branch, n, "dispatch")
        except _gitops.GitError as err:
            return "blocked", f"{err}. {kept}"
        print(f"  merged   {t['id']}  {where} moved: merged it into {branch}, running the gates on the merge "
              f"(pass {n}/{_config.REMERGE_ROUNDS})", flush=True)
        try:
            failed, fixable = _landing.merged_gates(t, base, wt, branch, pubs, info.get("rnd", 1), tier)
        except _gitops.GitError as err:
            failed, fixable = str(err), False
        except _runner.Killed as err:  # no verdict on the merge, so not a red one
            return "blocked", f"{err}. {kept}"
        if not failed:
            said = f"merged {where}, which had moved; the gates passed on the merge"
            if said not in (info.get("fixed") or ""):  # once, however many passes
                info["fixed"] = "; ".join(x for x in (info.get("fixed"), said) if x)
            return "done", ""
        print(f"  merged   {t['id']}  red on the merge with {where}: {failed}", flush=True)
        if not fixable:
            return "blocked", f"{failed} (on dispatch's merge of {where} into {branch}). {kept}"
        line.step_out(t["id"])  # a fix worker runs: the line goes on without it
        return fix_loop(t, tier, base, wt, branch, pubs, info, first=(failed, fixable),
                        merged=(_landing.merged_text(t, moved, branch), where))

    def take_turn(t, tier, base, pubs, info):
        """Wait until it's t's turn in line to merge a moved base in and land (LandingLine). Not
        for a task held for a human's accept: it lands nothing now, so it neither waits nor holds
        anyone up."""
        if _tasks.needs_accept(t, tier):
            return

        def say(other):
            print(f"  waiting  {t['id']}  in line behind {other} to land on {base}", flush=True)
        line.wait(t["id"], _landing.landing_targets(base, pubs), info, say)

    def catch_up(t, tier, base, wt, branch, pubs, info):
        """Before the state lock, on a branch whose gate passed: conflicts first (resolve, with
        conflict_rounds above 0), then, if a base moved and merges cleanly, a pass on its merge
        (remerge). A conflict with no conflict rounds is left to land(), which blocks on it as
        before. A branch whose bases haven't moved comes back as it went. The pass waits its turn in
        line (take_turn), so another task's landing can't move the base under it. Returns (verdict, reason)."""
        if _config.CONFLICT_ROUNDS:
            v, w = resolve(t, tier, base, wt, branch, pubs, info)
            if v != "done":
                return v, w
        take_turn(t, tier, base, pubs, info)
        try:
            moved = _landing.moved_bases(base, wt, branch, pubs)
        except _gitops.GitError as err:
            return "blocked", f"{err}. {_conflicts.kept_note(wt, branch, pubs)}"
        if not moved or not all(s["clean"] for s in moved):
            return "done", ""
        # one pass; a base that moved again meanwhile is found under the lock, which sends it back here
        return remerge(t, tier, base, wt, branch, pubs, info, moved)

    def until_done(t, base, wt, branch, pubs, verdict, why, info, tier=None, extra="", allow_quit=False):
        """A worker that stopped short (info["stopped"]: it timed out, errored, printed no JSON or
        no RESULT line) runs again on the same branch, up to --until-done times: its session
        resumed if resume_choice() allows, else a fresh worker. Also used for a fix-round or
        conflict-round worker that stopped short. A stop by the usage limit isn't one: it ends the
        loop as verdict `limited`, and uses up no round. On the task's own tier, also allow one retry
        of a worker's own block (`asked`), whether or not the run left edits or commits. Its result
        stands. Returns (verdict, reason)."""
        halts, tier, limit = [], tier or t["tier"], args.until_done
        while verdict == "blocked":
            # Invariant: the quit round never looks at the worktrees. Partial work is no obstacle (T-828).
            quit = (allow_quit and t["id"] not in quit_retried and info.get("asked")
                    and not why.startswith(("re-plan:", "outside:")) and not _fix_rounds.report_only(t))
            if not quit and not (limit and info.get("stopped")):
                break
            kind, after = ("quit", "quit") if quit else ("until-done", "until_done")
            if quit:
                closed = closed_hold(t)
                if closed:
                    info["retry_held"] = True
                    return closed
            else:
                halts.append(why)
            n, rounds = (1, 1) if quit else (len(halts), limit)
            stop = (f"; no until-done rounds left (--until-done {limit})" if n > rounds
                    else round_stop(info, info.get("round_cost", info.get("cost", 0)), info.get("rnd", 1) + 1,
                                    kind=kind))
            if stop:
                if quit:
                    info["retry_held"] = True
                    return "blocked", why + stop
                return "blocked", _fix_rounds.until_done_note(halts, stop)
            route = carry_route(t, tier)
            held = provider_hold(info, route)
            if held:  # the step it stopped in restarts once a probe answers, with no round used (T-552)
                return held
            info["rnd"] = rnd = info.get("rnd", 1) + 1
            session = info.get("session")
            resume, fresh_because = _fix_rounds.resume_choice(session, wt, task=t, route=route)
            fmt = dict(id=t["id"], n=n, rounds=rounds, why=why, branch=branch, wt=wt)
            tt = dict(t, tier=tier)
            prompt = _fix_rounds.QUIT_PROMPT if quit else _fix_rounds.UNTIL_DONE_PROMPT
            lines = _fix_rounds.QUIT_PROMPT if quit else _fix_rounds.UNTIL_DONE_LINES
            if quit:
                quit_retried.add(t["id"])
            if resume:
                _history.record("resumed", t, session=session, round=rnd, tier=tier, after=after)
                print(f"  {kind} {t['id']}  round {n}/{rounds} ({why}): resumed {session}", flush=True)
                v, w, finfo = _worker.run_worker(tt, base, wt, branch, pubs, args, agents, settings, rnd=rnd, resume=session,
                                         prompt=prompt.format(**fmt) + extra, after=after, route=route)
            else:
                if route.effort is None:
                    _history.record("dispatched", t, tier=tier, **_runner.route_fields(route), base=base,
                                    branch=branch, worktree=wt, companions=[c["name"] for c, _ in pubs],
                                    round=rnd, fresh_because=fresh_because, after=after)
                print(f"  {kind} {t['id']}  round {n}/{rounds} ({why}): fresh session ({fresh_because})",
                      flush=True)
                v, w, finfo = _worker.run_worker(tt, base, wt, branch, pubs, args, agents, settings, rnd=rnd,
                                         lines=lines.format(**fmt) + extra, after=after,
                                         fresh_because=fresh_because, route=route)
            info["round_cost"] = finfo.get("cost", 0)
            info["cost"] = info.get("cost", 0) + info["round_cost"]
            for k in ("found", "policy", "evidence", "decided"):
                info[k] = (info.get(k) or []) + (finfo.get(k) or [])
            info.update(log=finfo["log"], session=finfo.get("session") or session, asked=finfo.get("asked"),
                        questions=finfo.get("questions"), stopped=finfo.get("stopped"), limited=finfo.get("limited"),
                        offline=finfo.get("offline"), cli=finfo.get("cli", "claude"))
            with live_lock:
                live[t["id"]] = info["cost"]
            verdict, why = v, w
            if quit:
                break
        if halts:
            if verdict == "done":
                info["fixed"] = "; ".join(x for x in (info.get("fixed"),
                    f"finished after {len(halts)} stop(s): " + "; ".join(halts)) if x)
            elif verdict not in ("limited", OFFLINE):
                info["rounds"] = f" (until-done round {len(halts)}, after: " + "; ".join(halts) + ")"
        return verdict, why

    def resume_limited(t, base, wt, branch, pubs, lim):
        """Restart the step the usage limit stopped (`lim`: its `limited` history row). A worker
        or round: the worker's session resumed if resume_choice() allows (after a long wait it
        rarely does), else a fresh worker told what the round was fixing. `review`: no worker,
        the gate runs again. Returns (verdict, reason, info, the escalated tier or None).
        An `offline` row (park_offline's, T-552) restarts the same way, in an outage's words; a
        resumed session gets what the round was fixing too, as an outage may have held the round
        back before its worker ever started.
        With lim["_move"] (pick_move()'s, T-861) the step moves to another provider: a worker
        starts fresh on the move's route, and a review picks its reviewer again, avoiding the
        stopped provider."""
        move = lim.get("_move")
        step = str(lim.get("step") or "worker")
        tier = lim.get("tier") if lim.get("tier") in _config.WORKER_TIERS else t["tier"]
        up = tier if tier != t["tier"] else None
        carried = {"found": [tuple(x) for x in lim.get("found") or [] if isinstance(x, list) and len(x) == 3],
                   "evidence": [tuple(x) for x in lim.get("evidence") or [] if isinstance(x, list) and len(x) == 2],
                   "decided": [tuple(x) for x in lim.get("decided") or [] if isinstance(x, list) and len(x) == 3]}
        session = lim.get("session")
        off = lim.get("event") == OFFLINE
        tag, back, after = (("outage  ", "the API answers again", "outage") if off
                            else ("limit   ", "the limit has reset", "limit"))
        if move:
            tag, back = "move    ", f"moved from {move['from']} to {move['to']} ({move['why']})"
        if step == "review":
            print(f"  {tag} {t['id']}  {back}: reviewing again (the worker's commits are on {branch})", flush=True)
            return "done", "", dict(carried, session=session, log=lim.get("log") or "(none)", cost=0,
                                    limit_restart=True, rnd=lim.get("rnd") or 1, vfixes=lim.get("vfixes") or 0,
                                    vetoes=list(lim.get("vetoes") or []),
                                    gate_fails=dict(lim.get("gate_fails") or {}), review_route=lim.get("review_route"),
                                    **({"avoid": move["avoid"]} if move else {})), up
        what = _usage_limit.limit_step_text(step)
        text = lim.get("text") or ("an API outage" if off else "the usage limit")
        conflict = _questions.limited_conflict(lim)
        route = move["route"] if move else carry_route(t, tier)
        if move:  # a session can't move between providers: resume_choice() would say so too
            resume, fresh_because = False, (f"the worker provider changed from {move['from']} to {route.cli} "
                                            f"({move['why']})")
        else:
            resume, fresh_because = _fix_rounds.resume_choice(session, wt, task=t, route=route)
        tt = dict(t, tier=tier, escalated=True) if up else t
        if resume:
            _history.record("resumed", t, session=session, tier=tier, after=after, step=step)
            print(f"  {tag} {t['id']}  {back}: {what}, resumed {session}", flush=True)
            tail = (_questions.LIMIT_CONFLICT.format(n=conflict.get("round")) if conflict else "") + _fix_rounds.UNTIL_DONE_TAIL
            prompt = (OUTAGE_PROMPT.format(id=t["id"], what=what, text=text, branch=branch, wt=wt, tail=tail,
                                           round=_usage_limit.limit_round_lines(lim)) if off else
                      _usage_limit.LIMIT_PROMPT.format(id=t["id"], what=what, text=text, branch=branch, wt=wt, tail=tail))
            v, w, info = _worker.run_worker(tt, base, wt, branch, pubs, args, agents, settings, prompt=prompt, resume=session,
                                    after=after, route=route)
        else:
            print(f"  {tag} {t['id']}  {back}: {what}, fresh session ({fresh_because})", flush=True)
            lines = (_usage_limit.MOVE_LINES if move else OUTAGE_LINES if off else _usage_limit.LIMIT_LINES).format(
                what=what, text=text, frm=(move or {}).get("from"),
                round=_usage_limit.limit_round_lines(lim)) + _fix_rounds.UNTIL_DONE_TAIL
            v, w, info = _worker.run_worker(tt, base, wt, branch, pubs, args, agents, settings, lines=lines, after=after,
                                           fresh_because=fresh_because, route=route)
        info["fresh_because"] = info.get("fresh_because") or fresh_because
        info["resumed"] = resume and not info["fresh_because"]
        if info["fresh_because"]:
            _history.record("fresh_session", t, after=after, reason=info["fresh_because"],
                            **({"moved_from": move["from"], "moved_to": route.cli} if move else {}))
        for k in ("found", "evidence", "decided"):
            info[k] = carried[k] + (info.get(k) or [])
        info.update(step=step, kind=lim.get("kind"), fixing=lim.get("fixing"),
                    session=info.get("session") or session)
        # T-527: fix_loop goes on from the stopped run's counts, as conflict rounds do (`conflicts`)
        info.update(limit_restart=True, rnd=lim.get("rnd") or 1, vfixes=lim.get("vfixes") or 0,
                    vetoes=list(lim.get("vetoes") or []), gate_fails=dict(lim.get("gate_fails") or {}))
        return v, w, info, up

    def answered_conflict(t, wt, branch, pubs, info, conflict, verdict, why, after="the answer"):
        """The run that carries on a conflict round after a break: a human's answer to a question
        the round asked (`conflict` from asked_conflict()), or the usage limit's reset after it
        stopped the round (`conflict` from limited_conflict(), `after` "the usage limit"). Its merge
        gets that round's checks before the task goes on, as conflict_round() does. Returns
        (verdict, reason)."""
        n = conflict.get("round")
        what = "; ".join(s.get("reason") or "" for s in conflict["found"])
        info["conflicts"] = list(conflict.get("conflicts") or [])  # the rounds already run count
        info.update(step=f"conflict {n}", kind="conflict", fixing=conflict.get("body"))
        if verdict in ("asking", "limited", OFFLINE):  # parked again: the next run gets the checks too (T-110, T-185)
            info["conflict"] = conflict
        if verdict != "done":
            if verdict not in ("limited", OFFLINE):
                info["rounds"] = f" (conflict round {n}, after: {what})"
            return verdict, why
        try:
            found = _conflicts.conflict_refound(conflict, wt, pubs)
            failed = _conflicts.conflict_checks(found, branch)
            if not failed:
                _nested.bump_gitlinks(t, wt, branch, pubs)
        except _gitops.GitError as err:
            failed = str(err)
        if failed:
            info["asked"] = False
            return "blocked", f"{failed} (conflict round {n}, after: {what}). {_conflicts.kept_note(wt, branch, pubs)}"
        info["fixed"] = "; ".join(x for x in (info.get("fixed"), _conflicts.resolved_note(found)) if x)
        print(f"  conflict {t['id']}  round {n}, after {after}: merged; checking again", flush=True)
        return "done", ""

    def finish_resolved(e, info, live_key=None):
        """The epic e is complete but its branch can't merge as cut: its resolver (resolve_epic),
        then the gates on a clean merge into a moved trunk (gate_epic), outside the state lock, the
        calls' cost counted in `info` (so in --budget-total), then finish_epic under it. `live_key`
        (a task's or a finish job's) keeps the cost in live spend while it runs. Returns True when
        the epic merged."""
        eid = e["id"]
        st = pstate()
        capped = bool(st and not st["ok"])  # the resolver and a fix worker are calls too: none starts past budget_cap
        try:
            if capped and _gitops.branch_exists(_gitops.epic_branch(e)) \
                    and _gitops.merge_tree(_config.MAIN, _gitops.epic_branch(e))[0] is None:
                print(f"  {eid} is complete but not merged: no resolver, {_budget.cap_line(st)}. Merge it by hand, or run "
                      f"`ergon finish {eid} --resolve`")
                return False
            ok, why = (True, "") if capped else _epic_conflict.resolve_epic(e, args, info)
            if ok:  # a clean merge into a moved trunk: the gates run on it first (T-435)
                ok, why2 = _epic_conflict.gate_epic(e, args, info, agent=bool(_config.CONFLICT_ROUNDS) and not capped)
                why = why2 or why
        except Exception as err:  # noqa: BLE001 - the task has landed: an epic that won't finish never takes it down
            ok, why = False, f"the resolver crashed: {err}"
        finally:
            if live_key is not None:
                with live_lock:
                    live[live_key] = info.get("cost", 0)
        if not ok:
            print(f"  {eid} is complete but not merged: {why}. Merge it by hand, or run `ergon finish {eid} --resolve`")
            return False
        print(f"  conflict {eid}  {why}", flush=True)
        with _gitops.state_lock():
            try:
                _gitops.finish_epic(eid)
                return True
            except _gitops.GitError as err:
                print(f"  {eid} is complete but not merged: {err}")
        return False

    def finish_due(tasks):
        """Open epics every task of which is closed — complete but unmerged, e.g. the last task
        closed outside this run, or an earlier finish failed: their merge goes ahead of more task
        launches, each landing on the trunk in between only widening what it must cross. --ids or
        --tier scope the run to tasks; --epic to that epic."""
        if ids or args.tier:
            return []
        epics.update(_tasks.load(_config.EPICS))
        return [e for e in sorted(epics.values(), key=lambda e: _tasks.id_key(e["id"]))
                if e["status"] == "open" and (not args.epic or e["id"] == args.epic)
                and _gitops.epic_complete(e["id"], tasks)]

    def finish_sig(e):
        """What an epic's finish depends on: its branch's tip, the trunk's, and the dirty files in
        its worktree. A failed try repeats only once one of them moved — a resolver's miss or an
        uncommitted-change refusal won't go away on its own, and a moved base is a different merge."""
        branch = _gitops.epic_branch(e)
        where = _gitops.worktrees().get(branch)
        return (_gitops.tip(branch), _gitops.tip(_config.MAIN),
                tuple(_gitops.dirty_paths(where)) if where else ())

    def finish_job(e):
        """A pool job: finish an epic the scan found complete but unmerged (finish_resolved's
        resolve, gate and merge; the cost counts in --budget-total through `finishes`)."""
        eid, info = e["id"], {"cost": 0}
        cur = _tasks.load(_config.EPICS).get(eid)  # it may have merged or reopened since the scan queued this
        if cur and cur["status"] == "open" and _gitops.epic_complete(eid, _tasks.load(_config.ITEMS)):
            finish_resolved(cur, info, live_key=f"finish {eid}")
        return {"epic": eid, **info}

    def one(t, base, wt, branch, pubs, answered=None, lim=None):
        up = first = why1 = None
        epic_conflict = None  # an epic this task completed whose branch conflicts with the trunk
        # a question asked in a conflict round (T-110), or a conflict round the usage limit stopped
        # (T-185): its context, for the checks on the run that carries it on
        conflict = (_questions.limited_conflict(lim) if lim is not None else _questions.asked_conflict(t) if answered else None)
        # only a task that waits for a human's accept anyway: this path reruns no review, so it must never land by itself
        regate = (lim is None and not answered and _questions.ACCEPT_REMERGE_MARK in _report.last_note(t)
                  and _tasks.needs_accept(t))
        if regate:
            # `accept` merged in a base that moved while it waited, and its gates went red there, or the
            # base kept moving (T-196): no fresh attempt, the gates on the branch as accept left it, a
            # fix round if red. The earlier acceptance is not carried over.
            print(f"  merged   {t['id']}  accepted, but its merge with a moved base isn't green yet: "
                  "running the gates on it", flush=True)
            verdict, why, up = "done", "", None
            info = {"found": [], "evidence": [], "policy": [], "session": None, "log": "(none)", "cost": 0}
            skip_gate = False
        elif lim is None and not answered and _config.CONFLICT_ROUNDS and _questions.ACCEPT_CONFLICT_MARK in _report.last_note(t):
            # `accept` found the branch conflicting with its base (T-097): no fresh attempt at the task,
            # straight to the conflict round on the existing branch. The earlier acceptance is not carried over.
            print(f"  conflict {t['id']}  accepted, but its branch conflicts with its base: resolving it", flush=True)
            verdict, why, up = "done", "", None
            info = {"found": [], "evidence": [], "policy": [], "session": None, "log": "(none)", "cost": 0}
            skip_gate = True
        else:
            skip_gate = False
        if skip_gate or regate:
            pass
        elif lim is not None:  # the usage limit stopped it and has reset: restart that step
            verdict, why, info, up = resume_limited(t, base, wt, branch, pubs, lim)
            if up:
                first, why1 = t["tier"], lim.get("escalated") or (
                    "(before an API outage stopped it)" if lim.get("event") == OFFLINE else "(before the usage limit stopped it)")
        elif answered:  # a human answered its question: resume that session, or a fresh worker
            route = carry_route(t, t["tier"])
            resume, fresh_because = _fix_rounds.resume_choice(
                None if answered == _questions.NO_SESSION else answered, wt, task=t,
                route=route)
            if resume:
                _history.record("resumed", t, session=answered, tier=t["tier"], after="answer")
                print(f"  answer   {t['id']}  resumed {answered}", flush=True)
                note = _questions.ANSWER_NOTE + (_questions.ANSWER_CONFLICT.format(n=conflict.get("round")) if conflict else "")
                prompt = _questions.ANSWER_PROMPT.format(id=t["id"], qa=_questions.qa_text(t), note=note, branch=branch, wt=wt)
                verdict, why, info = _worker.run_worker(t, base, wt, branch, pubs, args, agents, settings,
                                                prompt=prompt, resume=answered, route=route)
            else:
                print(f"  answer   {t['id']}  fresh session ({fresh_because})", flush=True)
                verdict, why, info = _worker.run_worker(t, base, wt, branch, pubs, args, agents, settings,
                                                lines=_questions.answer_lines(t, conflict), fresh_because=fresh_because,
                                                route=route)
            info["fresh_because"] = info.get("fresh_because") or fresh_because
            info["resumed"] = resume and not info["fresh_because"]
            if info["fresh_because"]:
                _history.record("fresh_session", t, after="answer", reason=info["fresh_because"])
        else:  # a fresh worker, on the route the queue picked for it (T-860)
            verdict, why, info = _worker.run_worker(t, base, wt, branch, pubs, args, agents, settings,
                                                    route=picked.pop(t["id"], None))
        if not skip_gate and not regate:
            with live_lock:
                live[t["id"]] = info.get("cost", 0)
            verdict, why = until_done(t, base, wt, branch, pubs, verdict, why, info, tier=up, allow_quit=not up,
                                      extra=_questions.conflict_round_lines(conflict) if conflict else "")
        if (args.escalate and not up and verdict == "blocked" and info.get("asked") and not info.get("retry_held")
                and t["tier"] in _config.WORKER_TIERS[:-1]):
            # the worker itself reported blocked: retry once a tier up on the same branch
            up = _config.WORKER_TIERS[_config.WORKER_TIERS.index(t["tier"]) + 1]
            print(f"  escalate {t['id']}  {t['tier']}→{up}: {why}")
            # T-860: the higher tier picks its own provider; with none free it parks like a held one
            info2 = dict(info, step="worker", session=None)
            route2 = pick_worker(t, up)
            held = (provider_hold(info2, route2) if route2 else
                    held_hold(info2, up) or ("blocked", f"no listed provider can take the {up} worker"))
            _history.record("escalated", t, **{"from": t["tier"], "to": up,
                                               **_runner.route_fields(route2 or _worker.worker_route(up, agents)),
                                               "reason": why})
            first, why1 = t["tier"], why
            if held:
                v2, why = held
                info2["cost"] = 0
                for key in ("found", "policy", "decided"):
                    info2.pop(key, None)
            else:
                v2, why, info2 = _worker.run_worker(dict(t, tier=up, escalated=True), base, wt, branch, pubs, args, agents,
                                                    settings, route=route2)
            info2["cost"] = info.get("cost", 0) + info2.get("cost", 0)
            info2["found"] = (info.get("found") or []) + (info2.get("found") or [])
            info2["policy"] = (info.get("policy") or []) + (info2.get("policy") or [])
            info2["decided"] = (info.get("decided") or []) + (info2.get("decided") or [])
            verdict, info = v2, info2
        if conflict:
            verdict, why = answered_conflict(t, wt, branch, pubs, info, conflict, verdict, why,
                                             after="the answer" if lim is None else "the API outage"
                                             if lim.get("event") == OFFLINE else "the usage limit")
        with live_lock:
            live[t["id"]] = info.get("cost", 0)
        tier = up or t["tier"]
        if regate:
            try:
                moved = _landing.merged_refound(t, wt, pubs)
                failed, fixable = _landing.merged_gates(t, base, wt, branch, pubs, tier=tier)
            except (_gitops.GitError, _runner.Killed) as err:
                moved, (failed, fixable) = [], (str(err), False)
            if failed and fixable:
                where = _landing.bases_text(moved) or base
                verdict, why = fix_loop(t, tier, base, wt, branch, pubs, info, first=(failed, fixable),
                                        merged=(_landing.merged_text(t, moved, branch) if moved else "", where))
            elif failed:
                verdict, why = "blocked", f"{failed}. {_conflicts.kept_note(wt, branch, pubs)}"
        elif verdict == "done" and not skip_gate:
            verdict, why = fix_loop(t, tier, base, wt, branch, pubs, info)
        while True:  # a conflict, or a base that moved, found under the lock loops back here for another pass
            if verdict == "done":
                verdict, why = catch_up(t, tier, base, wt, branch, pubs, info)
                if skip_gate and verdict == "done":  # no conflict left to resolve: nothing has gated the branch yet
                    skip_gate = False
                    if not info.get("conflicts"):
                        line.step_out(t["id"])  # the gates and maybe fix workers: the line goes on without it
                        verdict, why = fix_loop(t, tier, base, wt, branch, pubs, info)
                        continue
            if verdict == "limited" and "resets_at" not in info:  # may probe: not under the lock
                info["resets_at"] = _limits.resets_at(info.get("limited") or {})
            if verdict == "done":  # back from a fix round, say: its turn again before it lands
                take_turn(t, tier, base, pubs, info)
            with _gitops.state_lock():  # also serializes every merge into a companion's trunk
                # T-507: `ergon close` takes a `doing` task, so a human may have closed this one while
                # it ran, and `t` is the task as it was at launch. Invariant: once a human closes a
                # task, nothing dispatch does afterwards lands its branch or writes its status. Its
                # status on disk, read here under the lock `close` takes too, is the one that counts:
                # done or dropped ends the run before anything below lands, parks or writes (no
                # status, Notes line, follow-up or epic finish). Branch and worktree stay; a
                # `closed_while_running` history row says what the run would have done.
                now = _tasks.load(_config.ITEMS).get(t["id"]) or {}
                if now.get("status") in ("done", "dropped"):
                    _history.record("closed_while_running", t, status=now["status"], verdict=verdict,
                                    reason=why, branch=branch, base=base, log=info.get("log"),
                                    session=info.get("session"))
                    verdict, why = "closed", (f"a human closed it as {now['status']} while it ran: nothing "
                                              f"landed, no status written. {_conflicts.kept_note(wt, branch, pubs)}")
                    print(f"  closed   {t['id']}  {why}", flush=True)
                    break
                # `t` is the task as it was at launch, so nothing the worker did to its file since
                # (dropping `accept:`, retiering) lets the branch skip a human's acceptance.
                if verdict == "done" and _tasks.needs_accept(t, *([up] if up else [])):
                    verdict, why = "review", (f"waits for a human: `ergon accept {t['id']}` lands it, `ergon reject "
                                              f"{t['id']} --reason R` sends it back. {_conflicts.kept_note(wt, branch, pubs)}"
                                              # the branch is in this clone only: the Note says which
                                              + (f" (held: {_tasks.clone_id()})" if claims else ""))
                    _history.record("review_hold", t, branch=branch, base=base)
                elif verdict == "done":
                    found = None
                    if _config.CONFLICT_ROUNDS:
                        try:
                            found = _conflicts.find_conflicts(base, wt, branch, pubs)
                        except _gitops.GitError:
                            found = None  # land() reports it
                    if found and not conflict_stop(info, len(info.get("conflicts") or []) + 1):
                        continue  # the base moved again since resolve(): another round, outside the lock
                    try:
                        moved = None if found else _landing.moved_bases(base, wt, branch, pubs)
                    except _gitops.GitError:
                        moved = None  # land() reports it
                    if moved and all(s["clean"] for s in moved) and info.get("remerges", 0) < _config.REMERGE_ROUNDS:
                        print(f"  merged   {t['id']}  {_landing.bases_text(moved)} moved again since the gates ran: "
                              "another pass", flush=True)
                        continue  # the base moved since the gates ran on the merge: another pass, outside the lock
                    if found:
                        n = conflict_seen(t, info, found)
                        verdict, why = "blocked", (
                            _conflicts.conflict_note("; ".join(s["reason"] for s in found), info.get("conflicts"),
                                          conflict_stop(info, n)) + f". {_conflicts.kept_note(wt, branch, pubs)}: merge by hand")
                    elif moved and all(s["clean"] for s in moved):
                        verdict, why = "blocked", f"{_landing.moving_note(moved, info.get('remerges', 0))}. {_conflicts.kept_note(wt, branch, pubs)}"
                    else:  # nothing moved; or a conflict with no conflict rounds, which land() blocks on
                        verdict, why = _landing.land(t, base, wt, branch, pubs)
                if verdict == "asking":
                    _questions.park(t, info, wt, branch, pubs)
                    if claims:  # T-526: the park Note names this clone, which keeps what the answer resumes
                        _claims.hold_parked(t["id"])
                    print(f"  asking   {t['id']}  {why}: `ergon answer {t['id']}`")
                elif verdict == "limited":
                    _usage_limit.park_limited(t, info, wt, branch, pubs, tier, info["resets_at"], escalated=why1 if up else None)
                    if claims:  # T-526: and only this clone resumes it, from its branch, session and history row
                        _claims.hold_parked(t["id"])
                    print(f"  limited  {t['id']}  {_usage_limit.limit_step_text(info.get('step'))} {why}; resumes at or after "
                          f"{_limits.clock(info['resets_at'])}")
                elif verdict == OFFLINE:  # not a fault: back to ready, no diagnosis, no human task (T-552)
                    park_offline(t, info, wt, branch, pubs, tier, escalated=why1 if up else None)
                    if claims:  # T-561: only this clone carries it on, from its branch and `offline` row
                        _claims.hold_parked(t["id"])
                    print(f"  offline  {t['id']}  {_usage_limit.limit_step_text(info.get('step'))}: {why}; back to "
                          "ready with its branch, carried on once a probe reaches the API")
                elif verdict in ("done", "review"):
                    _worker.put_status(t["id"], verdict, "; ".join(x for x in (
                        f"escalated {first}→{up}: {why1}" if up else "", info.get("fixed", ""),
                        why if verdict == "review" else "") if x) or None)
                    if up:
                        t2 = _tasks.load(_config.ITEMS)[t["id"]]
                        t2["tier"] = up
                        _tasks.dump(t2, _tasks.TASK_KEYS)
                    print(f"  {verdict:<8} {t['id']}  {why}")
                    if verdict == "done":
                        try:
                            for n in _policies.mark_enforced(t):
                                print(f"  policy   P-{n} is now enforced by {t['id']}")
                        except OSError as err:
                            print(f"  couldn't mark policies enforced by {t['id']}: {err}")
                else:
                    _worker.put_status(t["id"], "blocked", f"{why}{info.get('rounds', '')} (log {info['log']}"
                               + (f", `claude --resume {info['session']}` in {wt}" if info.get("session") and info.get("cli") != "codex" else "") + ")")
                    gate = re.search(r"verify \((\w+) gate\)", f"{why}{info.get('rounds', '')}")
                    # id: names this block for diagnose, which a second-resolution `at` can't (T-363)
                    info["block_id"] = os.urandom(6).hex()  # T-614: the base_red row names this block by it
                    _history.record("blocked", t, id=info["block_id"], reason=why, log=info.get("log"),
                                    session=info.get("session"),
                                    asked=bool(info.get("asked")),  # gate: the layer a red gate blocked it on
                                    **({"state_parent": _gitops.tip("HEAD", _config.STATE)} if claims else {}),
                                    **({"gate": gate[1]} if gate else {}))
                    print(f"  blocked  {t['id']}  {why}")
                if info.get("policy"):
                    cur = _tasks.load(_config.ITEMS)[t["id"]]
                    for title, why in info["policy"]:
                        _worker.add_note(cur, f"policy proposed: {title}" + (f" — {why}" if why else ""), who="worker")
                    _tasks.dump(cur, _tasks.TASK_KEYS)
                # a follow-up is approved by inheritance only from a run that finished, i.e. that
                # passed its reviewer when one is set: a vetoed or blocked run's findings wait for you
                # a limit stop or an outage keeps its FOUND lines in its `limited` or `offline` row: the restart carries them on
                for fid, title, st in _found.file_found(t, [] if verdict in ("limited", OFFLINE) else info.get("found") or [], epics,
                                                 vouch=verdict in ("done", "review")):
                    if st == "ready":
                        print(f"  ready    {fid}  (found by {t['id']}, approved by inheritance)  {title}")
                    else:
                        print(f"  proposed {fid}  (found by {t['id']})  {title}")
                    info.setdefault("filed", []).append((fid, st))
                # only now, with this task's follow-ups filed into its epic, is the epic complete or not:
                # a follow-up of its last task keeps it open until that follow-up is closed too
                e = epics.get(t.get("epic"))
                if verdict == "done" and e and _gitops.epic_complete(e["id"], _tasks.load(_config.ITEMS)):
                    try:
                        _gitops.finish_epic(e["id"])
                    except _gitops.StaleGateError:
                        epic_conflict = e  # clean but the trunk moved: finish_resolved gates the merge first (T-435)
                    except _gitops.ConflictError as err:
                        # the epic's branch conflicts with the trunk: its resolver runs once, outside the lock (T-096)
                        stop = (round_stop(info, info.get("round_cost", info.get("cost", 0)), 2, kind="conflict")
                                if _config.CONFLICT_ROUNDS else "")
                        if _config.CONFLICT_ROUNDS and not stop:
                            epic_conflict = e
                        else:
                            print(f"  {e['id']} is complete but not merged{stop}: {err}")
                    except _gitops.GitError as err:
                        print(f"  {e['id']} is complete but not merged: {err}")
                if verdict == "blocked" and info.get("base_red"):
                    layer, bbase, blog = info["base_red"]
                    hid, title, new = _found.file_gate_fix(t, layer, bbase, why, blog, epics)
                    print(f"  proposed {hid}  ({'medium' if new else 'already open'}, {t['id']} now depends on it)  {title}")
                    if info.get("block_id"):  # T-614: the victim waits on hid, with no agent diagnosis
                        _history.record("base_red", t, block_id=info["block_id"], fix=hid, layer=layer, base=bbase)
                elif verdict == "blocked" and info.get("asked") and _config.DIAGNOSE:
                    # durable (T-337): one next step per block, the diagnosis's; its replan files the human task
                    print(f"  pending  {t['id']}  no human task: its diagnosis decides the next step", flush=True)
                elif verdict == "blocked" and info.get("asked"):
                    hid, title = _found.file_human(t, why + info.get("base_green", ""), epics)
                    print(f"  proposed {hid}  (human, {t['id']} now depends on it)  {title}")
            break
        line.leave(t["id"])
        if epic_conflict and held_hold({}, "hard"):
            print(f"  paused   {epic_conflict['id']} is complete: its merge waits for the resolver's provider",
                  flush=True)
            epic_conflict = None
        if epic_conflict:
            eid = epic_conflict["id"]
            with flock:
                free = eid not in factive  # a finish already in flight (the scan's job, say) says how it ends
                if free:
                    factive.add(eid)
            if free:
                try:
                    ok = finish_resolved(epic_conflict, info, live_key=t["id"])
                finally:
                    with flock:
                        factive.discard(eid)
                if not ok and not (info.get("offline") or info.get("limited")):
                    fattempt[eid] = finish_sig(epic_conflict)  # the scan retries it once the world moves
        if claims:  # publish where it stopped (and what it filed) now, not at the next scan
            failed = _claims.sync_state()
            if failed:
                _claims.say_sync(f"{t['id']} {verdict} not pushed yet ({failed}); the next sync pushes it")
        return t, verdict, why, info

    def in_line(t, *rest):
        """one(), out of the landing line however it ends."""
        try:
            return one(t, *rest)
        finally:
            ended[t["id"]] = history_size()  # T-325: rows from here on are after its verdict
            line.leave(t["id"])

    def shared(a, b):
        """Paths both tasks name, or one inside the other (split on `/`). A task with no
        `touches:` overlaps every other task. A companion itself isn't shared: each task gets
        its own worktree of it, so only paths inside it that both name count. A function the
        map lists (`path/::fn`, T-145) is one more part, so different functions of a file don't
        overlap, the same one does, and a touch of the file overlaps all of them; any other
        function-level entry is its whole file (concepts.touch_parts)."""
        ta, tb = a.get("touches") or [], b.get("touches") or []
        if not ta or not tb:
            return [NO_TOUCHES]
        return _concepts.overlap(ta, tb, fmap, every_touch)

    def hold(a, b):
        """The paths that hold a back while b runs (shared()), or [] when they may run side by
        side. With hold_by = "component", touches that overlap hold only when the two share a
        component or either one's tags aren't known (concepts.apart); no touches always holds."""
        got = shared(a, b)
        if not got or cmap is None or got == [NO_TOUCHES]:
            return got
        comps, unknown = _concepts.apart(a, b, cmap)
        return got if comps or unknown else []

    def hold_fields(a, b):
        """What a `held` history row says about the components, with hold_by = "component"."""
        if cmap is None or shared(a, b) == [NO_TOUCHES]:
            return {}
        comps, unknown = _concepts.apart(a, b, cmap)
        return {"components": comps} if comps else {"untagged": unknown}

    def why_shared(a, b):
        got = shared(a, b)
        if got == [NO_TOUCHES]:
            who = [t["id"] for t in (a, b) if not t.get("touches")]
            return " and ".join(who) + (" has" if len(who) == 1 else " have") + " no touches: declared"
        why = "both touch " + ", ".join(got)
        whole = [n for t in (a, b) for n in _concepts.fn_notes(t, fmap, short=True)
                 if any(g.split(_concepts.FN_SEP)[0] == n.split(_concepts.FN_SEP)[0] for g in got)]
        if whole:  # a function-level touch the map doesn't list: say why it counts as its file
            why += " (counted as the whole file: " + "; ".join(dict.fromkeys(whole)) + ")"
        if cmap is None:
            return why
        comps, unknown = _concepts.apart(a, b, cmap)
        if comps:
            return why + "; both are about " + ", ".join(comps)
        if unknown:
            return why + "; no current concepts: tags on " + " and ".join(unknown) + " (`ergon tag`)"
        return why + ", but they share no component"

    def always_held(a, b, got):
        """Why a and b never run side by side whatever `overlap` is (T-197), else None: one has no
        touches:, a shared path is a gate file or reproduction, or their bases differ."""
        if got == [NO_TOUCHES]:
            return why_shared(a, b)
        for x in got:
            px = x.strip("/").split("/")
            for g in [*_config.GATE_FILES, _config.REPROS]:
                pg = g.strip("/").split("/")
                n = min(len(px), len(pg))
                if px[:n] == pg[:n] or (g in _config.GATE_FILES and _weakening.gate_file_hit(x)):
                    return f"{x} is a " + ("gate file" if g in _config.GATE_FILES else "reproduction path")
        # Different bases stay held (T-438, Chosen: defer). Two bases only meet when the epic finishes, and
        # that is where a collision shows up: a clean merge into a moved trunk is gated (T-435, gate_epic),
        # but with cold context and no owning worker. Whether to relax this waits on how often those
        # gated epic merges go red: `verify` rows with `merged: true`, `task` null and the epic set.
        # Invariant: this check comes after the gate-file/repro/no-touches holds, so a held row names those
        # first whatever the bases.
        ea, eb = (t.get("epic") if t.get("epic") in epics else None for t in (a, b))
        if ea != eb:
            return f"different bases ({ea or _config.MAIN} and {eb or _config.MAIN})"
        return None

    def beside_check(t, others):
        """Decide t against the running tasks `others`: (blocker, why, sharing), the blocker being
        the task t is held behind (None: it may launch), `sharing` the (task, paths) it runs beside.
        With hold_by = "component" (T-144), a task it shares paths but no component with doesn't
        count toward `overlap` (hold()); always_held() still holds it."""
        sharing = [(o, got) for o in others for got in [shared(t, o)] if got]
        for o, got in sharing:
            why = always_held(t, o, got)
            if why:
                return o, why, sharing
        counted = [(o, got) for o, got in sharing if hold(t, o)]
        if counted and len(counted) >= _config.OVERLAP:
            o, got = counted[0]
            return o, (f"{why_shared(t, o)} (overlap = {_config.OVERLAP}"
                       + (f", {len(counted)} running" if _config.OVERLAP > 1 else "") + ")"), sharing
        return None, None, sharing

    def also(t):
        return "".join(f" + {c['name']} {c['trunk']}" for c in _config.COMPANIONS if _nested.companion_touch(t, c))

    def n_kept(t, e):
        """How many kept reproductions t's harden proof would replay besides its own, as of now."""
        ref = _gitops.epic_branch(e) if e and _gitops.branch_exists(_gitops.epic_branch(e)) else _config.MAIN
        try:
            return len(_harden.kept_repros(ref, skip=_harden.harden_ids(t)))
        except _gitops.GitError:
            return 0

    battery_wait = None  # (percent, discharging) while a low battery pauses launches (T-400)
    if args.dry_run:
        tasks = _tasks.load(_config.ITEMS)
        plan = list(eligible(tasks))
        hrows = _history.read()
        offs = {t["id"]: carried_row(t, hrows) for t in plan}  # T-552: those an outage stopped
        rr = _config.REVIEW_ROUNDS
        rounds = f"up to {rr} fix round{'s' if rr != 1 else ''}" if rr else "no fix rounds"
        cr = _config.CONFLICT_ROUNDS
        crounds = f"up to {cr} conflict round{'s' if cr != 1 else ''}"
        fplan = finish_due(tasks)
        for e in fplan:
            print(f"  would run  finish   {e['id']}  every task closed: merge {_gitops.epic_branch(e)} into "
                  f"{_config.MAIN} ahead of queued tasks (the resolver, or the gates on its merge with a "
                  f"moved trunk, first if it can't land as cut)  {e['title']}")
        dry_pending = {}  # T-860: each task's worker pick counts as running for the next, as at launch

        def helper_model(name, agent):
            """The model a dry run names for helper agent `name`: its Claude definition's, or the route's."""
            route = _runner.helper_route(name)
            return agent()["model"] if route.cli == "claude" else route.model

        def dry_route(t, tier, call, count=False):
            """"<cli> <model>" of the route a launch at `tier` would take. With the chooser on, the
            pick reads each provider's last recorded reading and makes no model call (T-860)."""
            # T-875: name the exact model, as a launch does; pinned() keeps the family when the lookup fails
            row = pending_row(t) if count else None
            if count and (t.get("answered") or row) and (row or {}).get("step") != "review":
                route = task_route(t, row)  # it carries on its last run's route
                return f"{route.cli} {route.model}"
            if not chooser_on(tier):
                route = _runner.pinned(_worker.worker_route(tier, agents) if call == "worker" else _runner.resolve(tier))
                return f"{route.cli} {route.model}"
            worker = call == "worker"
            try:
                choice = _runner.choose(tier, call, budget=_budget.call_budget(args), recorded=True,
                                        effort=_worker.worker_level(t, tier) if worker else None,
                                        permission=args.permission_mode if worker else None,
                                        pending=dry_pending if worker else None,
                                        fallback=agents[f"task-{tier}"]["model"] if worker else None)
            except _runner.NoProvider as err:
                return "none free (" + "; ".join(f"{cli}: {why}" for cli, why in err.reasons.items()) + ")"
            if choice.undecided:  # no pick, so nothing counts as running for the next task
                return "chosen at launch (" + " or ".join(
                    f"{r.cli} {r.model}" for r in map(_runner.pinned, choice.undecided)) + ")"
            if count:
                dry_pending.setdefault(choice.route.cli, []).append("worker")
            route = _runner.pinned(choice.route)
            return f"{route.cli} {route.model}"

        def routes(t, tier, reviewed, count=False):
            text = f", worker {dry_route(t, tier, 'worker', count)}"
            if reviewed:
                text += f", reviewer {dry_route(t, _review.reviewer_tier(tier), 'text')}"
            return text

        if plan and len(_config.PROVIDERS) > 1:
            rooms, now, read = [], time.time(), False
            for cli in _config.PROVIDERS:
                st = _budget.room(cli, _budget.call_budget(args), now=now, recorded=True)
                if "problem" in st:
                    rooms.append(f"{cli}: {st['problem']}")
                elif st["room"] is None:
                    rooms.append(f"{cli}: no usage reading yet, a launch reads it")
                else:
                    read = True
                    rooms.append(f"{cli} {st['room']:.0f} points of room, from a reading "
                                 f"{max(0, now - st['read_at']) / 60:.0f} min old")
            print("  room       " + "; ".join(rooms)
                  + (" (the last recorded readings: a launch reads again)" if read else ""))
        for t in plan:
            e = epics.get(t.get("epic"))
            tier = t["tier"]
            reviewed = tier in _config.REVIEW
            choices = routes(t, tier, reviewed, count=True)
            if args.escalate and tier in _config.WORKER_TIERS[:-1]:
                up = _config.WORKER_TIERS[_config.WORKER_TIERS.index(tier) + 1]
                choices += f", if blocked at {tier}" + routes(t, up, reviewed or up in _config.REVIEW)
            print(f"  would run  {t['id']}  {t['tier']:<6}  on {_gitops.epic_branch(e) if e else _config.MAIN}"
                  + also(t) + (f", reviewed by {_review.reviewer_tier(t['tier'])} ({rounds})"
                               if t["tier"] in _config.REVIEW else "")
                  + (f", up to {_config.VERIFY_ROUNDS} verify fix round{'s' if _config.VERIFY_ROUNDS != 1 else ''}"
                     + (" (a red verify, a weakening veto or a failed harden proof each take one)"
                        if _worker.gate_cmds(t) else " (a weakening veto or a failed harden proof takes one; no gate command set)")
                     if _config.VERIFY_ROUNDS else "")
                  + "".join(f", {layer} gate `{cmd}`" for layer, cmd in _worker.gate_cmds(t))
                  + (f", harden proof of {len(_harden.harden_ids(t))} incident(s) on the {_harden.harden_layer(t)} gate"
                     f" then {n_kept(t, e)} kept reproduction(s) in {_config.REPROS}/ replayed on it"
                     if _harden.harden_ids(t) else "")
                  + (f", red-on-base proof if it changes {', '.join(_config.TESTS)}" if not _prove.prove_skip(t) else "")
                  + (f", {crounds} if its branch conflicts" if cr else "")
                  + (", gates rerun on its merge if its base moves" if _config.REMERGE_ROUNDS
                     else ", blocks if its base moves (remerge_rounds = 0)")
                  + (", one quit round if the worker blocks" if not _fix_rounds.report_only(t) else "")
                  + (f", escalates to {_config.WORKER_TIERS[_config.WORKER_TIERS.index(t['tier']) + 1]} if blocked"
                     if args.escalate and t["tier"] in _config.WORKER_TIERS[:-1] else "")
                  + (", held for your accept" if _tasks.needs_accept(t) else "")
                  + (f", up to {args.until_done} until-done rounds if its worker stops short" if args.until_done else "")
                  + (", resumes with your answer" if t.get("answered") else "")
                  + (f", restarts {_usage_limit.limit_step_text(_tasks.limited(t)[1])} (the usage limit has reset)"
                     if _tasks.limited(t) else "")
                  + (f", carries on {_usage_limit.limit_step_text(offs[t['id']]['step'])} (an API outage stopped "
                     "it; a probe first)" if offs.get(t["id"]) else "") + choices + f"  {t['title']}")
        bplan = to_break(tasks)
        bmodel = helper_model("breakdown", _breakdown.breakdown_agent) if bplan else ""
        for e in bplan:
            print(f"  would run  breakdown {e['id']}  {bmodel}, read-only in the main checkout, "
                  f"one call  {e['title']}")
        inc, new = _learn.pending() if _config.LEARN else ([], [])
        if new:
            print(f"  would run  learn on {len(inc)} uncited incident(s) ({len(new)} new) after the run, "
                  "one `claude -p` with no tools, only proposing")
        dplan = diagnose_due(tasks)
        for d, drow in dplan:
            if drow.get("_stage"):
                print(f"  would run  the base-red {drow['_stage']} step of {d['id']}, no agent")
                continue
            print(f"  would run  diagnose {d['id']}  {helper_model('diagnose', _diagnose.agent)}, read-only, the block of "
                  f"{drow.get('at')}, in a --jobs slot")
        pstale = {s: got for s, got in _prep.due().items() if got} if _config.PREP else {}
        if pstale:
            print("  would run  prep  " + prep_text(pstale)
                  + ", one prep job in a --jobs slot, with the rolling provider cap")
        if not plan and not bplan and not pstale and not dplan and not fplan:
            print("nothing to dispatch")
        _breakdown.obsidian_write_back(dry=True)
        if args.drain:
            print("  mode       drain: no --max, so every eligible task launches, auto-approved follow-ups too "
                  f"(follow_ups is ignored), until nothing runs and nothing is launchable; depth "
                  f"{_config.FOLLOW_UP_DEPTH} (follow_up_depth)")
        for provider in sorted(providers):
            print(f"  {_budget.cap_line(pstate(provider))}")
        if fu_cap and _config.FOLLOW_UP_DEPTH and not _config.signed() and not args.drain:
            print(f"  follow-ups  auto-approved follow-ups (bugfix, refactor, chore) a worker files may run in this "
                  f"same run, up to {_config.FOLLOW_UPS} (follow_ups), depth {_config.FOLLOW_UP_DEPTH} "
                  f"(follow_up_depth); they don't count toward --max")
        if plan or bplan:
            n = min(len(plan), args.max)
            vr = _config.VERIFY_ROUNDS
            mr = _config.REMERGE_ROUNDS
            counted = set()

            def max_calls(t):
                """Calls `t` may make: its worker; a second worker a tier up
                if --escalate retries it; then fix_loop's calls: per verify fix round a fix worker
                (a red verify, a weakening veto or a failed harden proof, so with or without a gate
                command), and for a reviewed tier the review plus every fix round
                (a fix worker and a review again); and per conflict round a worker plus those
                fix_loop calls again, since resolve() reruns fix_loop on the merge with its verify fix
                rounds and review rounds counted from zero (T-111)."""
                verified = bool(vr)
                if verified:
                    counted.add("verify")

                def after(reviewed):
                    if reviewed:
                        counted.add("review")
                    return (1 + 2 * rr if reviewed else 0) + (vr if verified else 0)
                def remerged(reviewed):
                    # a red merge pass runs fix_loop(first=...): verify fix rounds shared (counted above),
                    # but review rounds restart at zero, so the review and its fix rounds may rerun per pass
                    if reviewed and mr:
                        counted.add("remerge")
                    return mr * (1 + 2 * rr) if reviewed else 0
                own = t["tier"] in _config.REVIEW
                if cr:
                    counted.add("conflict")
                calls = 1 + after(own) + cr * (1 + after(own)) + remerged(own)
                if args.escalate and t["tier"] in _config.WORKER_TIERS[:-1]:
                    counted.add("escalate")  # after it the tier that finished is reviewed too
                    up = _config.WORKER_TIERS[_config.WORKER_TIERS.index(t["tier"]) + 1]
                    reviewed = own or up in _config.REVIEW
                    calls = max(calls, 2 + after(reviewed) + cr * (1 + after(reviewed)) + remerged(reviewed))
                if args.until_done:
                    counted.add("until-done")
                if not _fix_rounds.report_only(t):
                    counted.add("quit")
                    calls += 1
                return calls + args.until_done
            # The n costliest count, so the estimate stays an upper bound whichever tasks launch.
            calls = sorted((max_calls(t) for t in plan), reverse=True)[:n]
            # An epic whose open tasks all sit in the plan may complete, so its resolver (one call, once)
            # may run when the last one lands (T-096).
            resolvers = 0
            if cr:
                planned = {t["id"] for t in plan}
                for eid in {t.get("epic") for t in plan if t.get("epic")}:
                    open_ = [k["id"] for k in tasks.values()
                             if k.get("epic") == eid and k["status"] not in ("done", "dropped")]
                    if open_ and all(i in planned for i in open_):
                        resolvers += 1
                if resolvers:
                    counted.add("resolver")
            # what reruns on the merge after a conflict round: fix_loop, its rounds counted afresh
            again = " and ".join(x for k, x in (("verify", "the verify fix rounds"),
                                                ("review", "the review" + (" and its fix rounds" if rr else ""))) if k in counted)
            again = f", then {again} again" if again else ""
            what = [x for k, x in (
                ("escalate", "a second worker if --escalate retries it a tier up"),
                ("review", f"the review and {rounds}" + (" (a fix and a review each)" if rr else "")
                           + " for a reviewed tier"),
                ("verify", f"up to {vr} verify fix round{'s' if vr != 1 else ''} (a fix each) "
                           "(with or without a verify: a weakening veto or failed harden proof takes one too)"),
                ("conflict", f"{crounds} (a worker each{again}) if the branch conflicts"),
                ("remerge", f"up to {mr} merge pass{'es' if mr != 1 else ''} (the review"
                            + (" and its fix rounds" if rr else "") + " each, if the merge goes red; "
                            "a fix call that uses no round, an `outside:` answer or a prove waiver, is not counted)"),
                ("until-done", f"up to {args.until_done} until-done rounds (a worker each) if it stops short"),
                ("quit", "one quit round if the worker blocks"),
                ("resolver", f"{resolvers} epic resolver call{'s' if resolvers != 1 else ''} "
                             "(one per epic whose last task lands, if its branch conflicts)"))
                if k in counted]
            total_calls = sum(calls) + len(bplan) + resolvers
            print(f"  estimated at most {total_calls} call{'s' if total_calls != 1 else ''} for {n} task(s)"
                  + (f" and {len(bplan)} breakdown(s)" if bplan else "")
                  + (", counting a task as its worker plus " + ", plus ".join(what) if what else "")
                  + ", not counting auto-approved follow-ups")
        # Shared touches: whichever lands second (task into epic, or epic into trunk) may conflict,
        # so a task sharing a path with an earlier one is held until that one lands.
        # hold_by = "component": a shared path alone doesn't hold, so `beside` lists those pairs.
        if cmap is not None:
            print('  hold_by    component: tasks whose touches overlap run side by side unless they share a '
                  'component, or one has no current concepts: tags')
        started = []  # with overlap above 1: the plan's tasks that may run together
        for i, a in enumerate(plan):
            blocker, why, sharing = beside_check(a, plan[:i] if _config.OVERLAP == 1 else started)
            if blocker:
                print(f"  held       {a['id']} behind {blocker['id']}: "
                      + (why if _config.OVERLAP > 1 else
                         (cmap is not None and always_held(a, blocker, shared(a, blocker)))
                         or why_shared(a, blocker)))
            else:
                started.append(a)
                for b, _ in sharing:
                    print(f"  beside     {a['id']} with {b['id']}: {why_shared(a, b)}"
                          + (f" (overlap = {_config.OVERLAP})" if _config.OVERLAP > 1 else ""))
        for a in plan:
            for b in (t for t in tasks.values() if t["status"] in ("doing", "review")):
                if shared(a, b):
                    print(f"  overlap    {a['id']} and {b['id']} ({b['status']}) {why_shared(a, b)}")
    else:
        running, launched, active = {}, 0, {}  # active: running task id -> task
        worker_locks = {}
        fu_launched = 0  # auto-approved follow-ups launched, bounded by follow_ups
        limit_wait = offline_wait = False
        awake = _awake.WakeHold()  # the device stays awake exactly while `running` is non-empty (T-400)
        next_dim, dim_said = 0.0, False  # T-418: while it is, a closed lid sleeps the display
        probe_limited_said = False  # a scan's probe already reported the limit still holding
        capped_said = set()  # (cap, task id) pairs already reported as held back by a cap
        held_by_cap = held_said = False  # budget_cap holds launches this scan; said so since it began to
        if args.drain:
            print("draining the queue: no --max or follow_ups cap; stops when nothing is left to launch"
                  " or budget_cap is reached", flush=True)
        held_on = {}  # task id -> the running task it was last recorded held behind
        stops, tick = [], 0.25

        on_sigint = sigint_handler(stops, standing)
        known = _tasks.load(_config.ITEMS)
        # T-860: each launch may run on any of its candidates, so each one's window is checked
        selected = [(t, launch_clis(t)) for t in eligible(known)]
        helpers = {cli for step, *_ in prep_keys() for cli in candidates(_config.HELPERS[step])} if _config.PREP else set()
        if to_break(known):
            helpers.update(candidates(_config.HELPERS["breakdown"]))
        if any(not row.get("_stage") for _, row in diagnose_due(known)):
            helpers.update(candidates(_config.HELPERS["diagnose"]))
        if finish_due(known):  # the conflict resolver: not a helper, it stays on the hard tier
            helpers.update(candidates("hard"))
        if learn_due():
            helpers.update(candidates(_config.HELPERS["learn"]))
        known_claude = any("claude" in clis or
                           (t["tier"] in _config.REVIEW and "claude" in candidates(_review.reviewer_tier(t["tier"])))
                           for t, clis in selected)
        codex_only = bool(selected) and not known_claude and "claude" not in helpers and all(
            not args.escalate or "claude" not in candidates(_review.reviewer_tier(t["tier"]))
            for t, _ in selected)
        probing = (not codex_only and (not helpers or known_claude or "claude" in helpers)
                   and _runner.available() and _limits.enabled())
        selected_providers = helpers | {cli for _, clis in selected for cli in clis}
        if known_claude:
            selected_providers.add("claude")
        for provider in sorted(selected_providers):
            st = pstate(provider, pending=True)
            print(_budget.cap_line(st), flush=True)
            if st["ok"] and not _runner.usage_windows(provider):
                if provider == "claude" and probing and _limits.reachable() is False:
                    trip("the Claude API did not answer")
                else:
                    unavailable_windows.add(provider)
                    print(f"refused: {provider} reports no verified usage window", file=sys.stderr, flush=True)
        if selected_providers and selected_providers <= unavailable_windows:
            raise SystemExit(1)
        parked = []
        for tid in parked_offline(known):
            row = carried_row(known[tid])
            if (row and row.get("cli", "claude") == "claude" and known[tid]["tier"] in _config.WORKER_TIERS
                    and task_route(known[tid], row).cli == "claude"):
                parked.append(tid)
        if parked:  # T-552: an earlier run's outage stopped these, so the first scan probes before any launch
            outage = {"text": f"an earlier API outage stopped {', '.join(parked)}", "next": 0.0}
            print(f"  outage   {', '.join(parked)} wait at ready after an API outage: the first scan probes the "
                  "API before launching anything", flush=True)
        old_handler = signal.signal(signal.SIGINT, on_sigint)
        next_scan, scan = 0.0, True
        put_state("running")
        next_beat = time.monotonic() + args.interval
        try:
            with ThreadPoolExecutor(max_workers=args.jobs) as pool:
                last_iter = time.time()
                recovered = False  # T-650: recover_stranded ran this run
                while True:
                    stopping = bool(stops) or reloading
                    # the monotonic clock stops in system sleep (macOS), so next_scan would lag by the
                    # sleep: a gap in wall time scans at once, which resumes a limit that reset meanwhile
                    woke = time.time()
                    if slept_gap(last_iter, woke, args.interval):
                        # T-650: not `line`, which is the run's LandingLine every finished task lands through
                        for said in slept_lines(last_iter, woke, paused):
                            print(said, flush=True)
                        _history.record("slept", start=_history.iso(last_iter), end=_history.iso(woke),
                                        seconds=int(woke - last_iter))
                        scan = True
                    last_iter = woke
                    # T-524: each scan first checks the package on disk against the code this run loaded.
                    # Every launch is in the scan below, so a loop that is reloading launches nothing more:
                    # it goes idle as its running work finishes, however busy the queue, then exits
                    if scan and not stopping and loaded and code_changed is None \
                            and _standing.code_fingerprint() not in (loaded, None):
                        code_changed = time.time()
                        if standing:
                            reloading = stopping = True
                            print("  reload   ergon/ changed since this loop started: it launches nothing more; once "
                                  "running work finishes it exits and the supervisor starts it on the new code",
                                  flush=True)
                            put_state("paused", why="reload: ergon/ changed; running work finishes first")
                        else:
                            print("  stale    ergon/ changed since this run started: it keeps the code it started "
                                  "with; stop it and start it again to load the new code", flush=True)
                    if scan and not stopping:
                        # shared mode: see what the team did (approvals, claims) before choosing
                        unsynced = _claims.sync_state() if claims and (launched < args.max or fu_launched < fu_cap) \
                            else None
                        if unsynced:
                            _claims.say_sync(f"failed, so nothing launches this scan: {unsynced}")
                        # T-650: once a run, before its first launch (in shared mode once a sync held),
                        # what a dead dispatch left at doing goes back to ready, to be carried on
                        if not recovered and not unsynced and \
                                (not claims or ((launched < args.max or fu_launched < fu_cap))):
                            recovered = True
                            with _gitops.state_lock("dispatch"):
                                recover_stranded()
                        # T-552: while an API outage pauses launches, one probe once its wait is up: an
                        # answer resumes them; no answer (or an inconclusive probe) waits twice as long
                        if outage and time.time() >= outage["next"]:
                            ok = _limits.reachable()
                            if ok:
                                outage = None
                                print("  outage   probe: the API answers again; launches resume", flush=True)
                            else:
                                outage["next"] = time.time() + back_off()
                                print("  outage   probe: " + ("still can't reach the API" if ok is False
                                                             else "`claude` gave no answer")
                                      + f"; the next at {time.strftime('%H:%M:%S', time.localtime(outage['next']))}",
                                      flush=True)
                        offline_wait = outage is not None  # nothing that calls the API launches this scan
                        # the lock is held only for the scan, so `approve` works between scans
                        limit_wait = paused > time.time()  # the usage limit: nothing launches before its reset
                        # T-266: a wait trusts a recorded reset that may be stale (the login changed, the
                        # limit lifted early), so before honoring it re-check the limit itself: one probe a
                        # scan, only while something waits on it. Free -> this scan ignores ahead marks;
                        # still limited -> wait out the fresher reset it names; inconclusive -> wait as before.
                        limit_free = False
                        if probing and not offline_wait and (limit_wait or parked_limited(time.time())):
                            chk = _limits.active()
                            if chk and chk.get("free"):
                                limit_free, paused, limit_wait, probe_limited_said = True, 0.0, False, False
                                hit_said = 0.0
                                print("  limit    probe: this login isn't limited; resuming parked work",
                                      flush=True)
                            elif chk and chk.get("limited"):
                                s = chk["limited"]
                                r = s["resets_at"] if isinstance(s.get("resets_at"), (int, float)) \
                                    and s["resets_at"] > time.time() \
                                    else int(time.time() + _limits.RETRY_MINUTES * 60)
                                if not probe_limited_said:
                                    print(f"  limit    probe: still limited until {_limits.clock(r)}",
                                          flush=True)
                                    probe_limited_said = True
                                paused, limit_wait = r, True
                        # T-400: one cheap battery read a scan; discharging below BATTERY_LOW launches
                        # nothing, so running work finishes, the hold drops and the device may sleep
                        low = _awake.low_battery()
                        if low and not battery_wait:
                            print(f"  battery  discharging at {low[0]}%: nothing launches until it charges or "
                                  f"reaches {_awake.BATTERY_LOW}%; running workers finish", flush=True)
                        elif battery_wait and not low:
                            print("  battery  charging or back at "
                                  f"{_awake.BATTERY_LOW}%: launches resume", flush=True)
                        battery_wait = low
                        if args.watch:
                            for provider in tuple(unavailable_windows):
                                if _runner.usage_windows(provider):
                                    unavailable_windows.remove(provider)
                        with _gitops.state_lock():
                            # budget_cap: spend read back from the history, so a restart doesn't reset it;
                            # it frees up as old spend leaves its span, so --watch waits rather than ends
                            st = pstate()
                            held_by_cap = bool(st and not st["ok"])
                            cap_waits.clear()
                            limited_until.clear()
                            codex_waiting.clear()
                            claude_waiting.clear()
                            state =_tasks.load(_config.ITEMS)
                            if not unsynced:
                                # Let a worker finish recording its verdict before releasing its block.
                                _diagnose.release_blocked(state, active)
                            if not (held_by_cap or unsynced or battery_wait):
                                readied(state)
                            queue = []
                            if not (held_by_cap or unsynced or battery_wait):
                                for candidate in eligible(state, limit_free):
                                    # T-860: a held provider skips the task only when no other candidate is free
                                    if any([free_now(cli, candidate["id"]) for cli in launch_clis(candidate, limit_free)]):
                                        queue.append(candidate)
                            if first_ready is None and not unsynced and not battery_wait and (queue or not (limit_wait or offline_wait)):
                                first_ready = {t["id"] for t in queue}
                            # a complete epic merges ahead of more task launches: a clean finish lands
                            # here under the lock; a conflicted or stale-gated one claims the next free
                            # slot for finish_job before the queue's tasks take it. With conflict_rounds
                            # = 0 a conflicting branch is reported, not resolved (as at a task's landing).
                            if not (held_by_cap or unsynced or battery_wait):
                                for e in finish_due(_tasks.load(_config.ITEMS)):
                                    eid = e["id"]
                                    with flock:
                                        if eid in factive or fattempt.get(eid) == finish_sig(e):
                                            continue
                                        try:
                                            _gitops.finish_epic(eid)
                                            continue
                                        except (_gitops.StaleGateError, _gitops.ConflictError) as err:
                                            if len(running) >= args.jobs:
                                                continue  # a free slot takes it first next scan
                                            if isinstance(err, _gitops.ConflictError) and not _config.CONFLICT_ROUNDS:
                                                fattempt[eid] = finish_sig(e)
                                                print(f"  {eid} is complete but not merged: {err}")
                                                continue
                                            if not tier_ready("hard", eid):
                                                continue
                                            sig = finish_sig(e)
                                            fattempt[eid] = sig
                                            factive.add(eid)
                                            print(f"  finish   {eid}  every task closed: its merge into {_config.MAIN} "
                                                  "takes a slot ahead of queued tasks", flush=True)
                                            running[pool.submit(slot, finish_job, e)] = f"finish {eid}"
                                        except _gitops.GitError as err:
                                            fattempt[eid] = finish_sig(e)
                                            print(f"  {eid} is complete but not merged: {err}")
                            cap_held = {}
                            while queue and len(running) < args.jobs:
                                t = queue.pop(0)
                                # an auto-approved follow-up isn't one of the --max, but follow_ups bounds them
                                follow = _tasks.is_auto(t)
                                moving = bool(move_clis(t, None, limit_free))  # T-861: a move is no new launch
                                if follow and not moving and fu_launched >= fu_cap:
                                    cap_held.setdefault(f"follow_ups ({fu_cap})", []).append(t["id"])
                                    continue
                                if not follow and not moving and launched >= args.max:
                                    cap_held.setdefault(f"--max ({args.max})", []).append(t["id"])
                                    continue
                                behind, why_held, sharing = beside_check(t, active.values())
                                if behind:  # held: stays eligible, retried when a running task lands
                                    if held_on.get(t["id"]) != behind["id"]:  # once per blocker, not per scan
                                        held_on[t["id"]] = behind["id"]
                                        _history.record("held", t, behind=behind["id"], touches=shared(t, behind),
                                                        why=why_held, **hold_fields(t, behind))
                                    continue
                                # running tasks it shares paths with: no shared component (hold_by =
                                # "component") or fewer than `overlap` of them
                                # T-860: a fresh worker's provider is picked once, here, as it leaves the queue
                                fresh = not (t.get("answered") or _tasks.limited(t) or carried_row(t))
                                move = None if fresh else pick_move(t, limit_free)  # T-861
                                if move is False:  # it may only move, and no provider can take it now
                                    if _tasks.limited(t):  # so --drain still waits for its reset
                                        limited_until[t["id"]] = _tasks.limited(t)[0]
                                    continue
                                route = (pick_worker(t, t["tier"]) if fresh else
                                         move["route"] if move and move["route"] else carry_route(t, t["tier"]))
                                if route is None:  # no provider can take it now: it stays ready
                                    continue
                                beside = [o["id"] for o, _ in sharing]
                                tried.add(t["id"])
                                ended.pop(t["id"], None)  # T-325: its last verdict is used up
                                # An answered question rides along to the worker; the mark goes with
                                # the launch, so a retry after this run starts over.
                                answered = t.get("answered") or None
                                lim = _tasks.limited(t)  # the usage limit stopped it and has reset
                                mark = t.get(_usage_limit.LIMITED) if lim else None
                                off = None if lim else carried_row(t)  # T-552: an API outage stopped its last run
                                off_held = bool(claims and _claims.offline_hold(t))  # T-561, T-652: the claim releases it
                                if claims:  # pushed ready -> doing before anything else
                                    lost = _claims.claim(t["id"], mark)
                                    if lost:
                                        skipped[t["id"]] = lost
                                        print(f"  claimed  {t['id']}  {lost}", flush=True)
                                        drop_pick(t["id"])
                                        continue
                                    t = _tasks.load(_config.ITEMS)[t["id"]]  # as the sync merged it
                                    # the claim's merge may have brought in an edit to the brief
                                    # (or to its epic's)
                                    now_apr = _gitops.approvals()
                                    why = now_apr.problem(t)
                                    why = f"approval doesn't verify: {why}" if why else None
                                    if not why:
                                        epics.update(_tasks.load(_config.EPICS))
                                        why = _tasks.epic_problem(_tasks.epic_of(t, epics), now_apr)
                                    if why:
                                        skipped[t["id"]] = why
                                        print(f"  skipped  {t['id']}  {why.split(':')[0]}", flush=True)
                                        _claims.unclaim(t["id"], answered, push=True, limited=mark, held=off_held)
                                        drop_pick(t["id"])
                                        continue
                                try:
                                    base, wt, branch, pubs = _worker.prepare(t, epics)
                                except _gitops.GitError as err:
                                    skipped[t["id"]] = f"couldn't make a worktree: {err}"
                                    if claims:
                                        _claims.unclaim(t["id"], answered, push=True, limited=mark, held=off_held)
                                    drop_pick(t["id"])
                                    continue
                                if not claims:
                                    _worker.put_status(t["id"], "doing", drop=("answered", _usage_limit.LIMITED))
                                if move:  # T-861: `ergon show` shows the move in its Notes
                                    _worker.put_status(t["id"], "doing", _usage_limit.move_note(move, lim[1] if lim else
                                                                                               off.get("step")))
                                if fresh:
                                    picked[t["id"]] = route
                                fields = dict(pid=os.getpid(), **_weakening.approval_record(t),
                                              **({"answered": True} if answered else {}),
                                              **({"moved_from": move["from"], "moved_to": move["to"]} if move else {}),
                                              **({"after": "limit", "step": lim[1]} if lim else
                                                 {"after": "outage", "step": off.get("step") or "worker"} if off else {}),
                                              **({"beside": beside,
                                                  "beside_touches": sorted({x for _, g in sharing for x in g})}
                                                 if sharing else {}))
                                event = "dispatched"
                                if route.effort is not None:
                                    event = "dispatch_claimed"
                                    t["_dispatch"] = fields
                                _history.record(event, t, tier=t["tier"], **_runner.route_fields(route),
                                                **_runner.effort_fields(route), base=base, branch=branch, worktree=wt,
                                                companions=[c["name"] for c, _ in pubs], **fields)
                                print(f"  doing    {t['id']}  {t['tier']:<6}  {branch} from {base}"
                                      + also(t) + (f"  (after the usage limit: {_usage_limit.limit_step_text(lim[1])})" if lim else "")
                                      + (f"  (after an API outage: {_usage_limit.limit_step_text(off.get('step'))})" if off else "")
                                      + (f"  (moved from {move['from']} to {move['to']}: {move['why']})" if move else "")
                                      + (f"  (beside {', '.join(beside)}: touches overlap, "
                                         + ("no shared component" if not any(hold(t, o) for o, _ in sharing)
                                            else f"overlap = {_config.OVERLAP}") + ")"
                                         if beside else "")
                                      + f"  {t['title']}"
                                      + ("" if follow or lim or off or t["id"] in first_ready else "  (approved during this run)"))
                                row = (_usage_limit.limited_row(t) or {"step": lim[1]}) if lim else off
                                if move:  # resume_limited() restarts the step on the move's route
                                    row = dict(row, _move=move, **({"review_route": None} if move["review"] else {}))
                                worker_locks[t["id"]] = _gitops.worker_lock(t["id"])
                                running[pool.submit(slot, in_line, t, base, wt, branch, pubs, answered, row)] = t["id"]
                                active[t["id"]] = t
                                if move:
                                    pass
                                elif follow:
                                    fu_launched += 1
                                else:
                                    launched += 1
                            for why_cap, held_ids in cap_held.items():
                                new = [i for i in held_ids if (why_cap, i) not in capped_said]
                                if new:
                                    capped_said.update((why_cap, i) for i in new)
                                    print(f"  capped   {why_cap} keeps {', '.join(new)} from launching; "
                                          "still ready for the next run"
                                          + ("" if not args.watch else " (--watch has nothing else to launch)"
                                             if not running and len(new) == len(held_ids) else ""), flush=True)
                            # an approved epic with no tasks: break it down (a slot, not a launch)
                            bq = [] if held_by_cap or unsynced or battery_wait \
                                or len(running) >= args.jobs else \
                                to_break(_tasks.load(_config.ITEMS))
                            if bq and not tier_ready(_config.HELPERS["breakdown"], "breakdown"):
                                bq = []
                            while bq and len(running) < args.jobs:
                                e = bq.pop(0)
                                broken.add(e["id"])
                                mine = None
                                if claims:  # pushed before the agent launches, as a task's claim is
                                    mine, lost = _claims.claim_breakdown(e["id"], args.timeout)
                                    if lost:
                                        print(f"  claimed  breakdown {e['id']}  {lost}", flush=True)
                                        continue
                                    e = _tasks.load(_config.EPICS)[e["id"]]  # as the claim's merge left it
                                print(f"  breakdown {e['id']}  read-only in {_config.HOME}  {e['title']}", flush=True)
                                running[pool.submit(slot, break_down, e, mine)] = e["id"]
                            # --watch: new incidents become proposed harden tasks each scan (learn = true)
                            if (args.watch and not held_by_cap and not unsynced and not battery_wait
                                    and len(running) < args.jobs
                                    and "learn" not in running.values() and learn_due()
                                    and tier_ready(_config.HELPERS["learn"], "learn")):
                                running[pool.submit(slot, learn_job)] = "learn"
                            # T-337: each undiagnosed block (this run's or an earlier one's), a diagnosis in a slot
                            dq = [] if held_by_cap or unsynced or battery_wait \
                                or len(running) >= args.jobs \
                                else diagnose_due(_tasks.load(_config.ITEMS))
                            if dq and not tier_ready(_config.HELPERS["diagnose"], "diagnose"):
                                dq = [(t, row) for t, row in dq if row.get("_stage")]
                            while dq and len(running) < args.jobs:
                                d, drow = dq.pop(0)
                                diag_asked.add(diag_key(d["id"], drow))
                                dmine = None
                                # a base-red step is claimed too (T-622), and re-checks its stage under the lock
                                if not args.dry_run:  # shared: pushed before the opus call, as a breakdown's
                                    # claim is (T-373); local: written under this lock for this checkout's
                                    # other dispatch processes (T-377)
                                    dmine, lost = _claims.claim_diagnosis(d["id"], drow, args.timeout)
                                    if lost:
                                        print(f"  claimed  diagnose {d['id']}  {lost}", flush=True)
                                        continue
                                    d = _tasks.load(_config.ITEMS)[d["id"]]  # as the claim's merge left it
                                print(f"  diagnose {d['id']}  read-only, the block of {drow.get('at')}", flush=True)
                                running[pool.submit(slot, diagnose_job, d, drow, dmine)] = "diagnose " + d["id"]
                            # stale prep work (fill, grade, tag, quiz, restate, mock, arch, diagram): one prep job in a slot, every scan
                            if (not held_by_cap and not unsynced and not battery_wait
                                    and len(running) < args.jobs and "prep" not in running.values() and prep_due()
                                    and any(tier_ready(_config.HELPERS[step], "prep") for step, *_ in prep_keys() - prep_asked)):
                                running[pool.submit(slot, prep_job)] = "prep"
                            if cap_waits and not running:
                                held_by_cap = True
                                st = min(cap_waits.values(), key=lambda s: s["frees"] or float("inf"))
                            if held_by_cap and not held_said:
                                print(f"  capped   {_budget.cap_line(st)}", flush=True)
                            held_said = held_by_cap
                        # while the usage limit holds, the next scan is at its reset — but a probe can
                        # clear it sooner (T-266), so with probes on it re-checks each interval
                        delay = args.interval if probing or queue or codex_waiting else max(args.interval, paused - time.time())
                        next_scan = time.monotonic() + delay
                        last_scan = time.time()
                        if unsynced:
                            put_state("paused", why=f"sync failed: {unsynced}", until=last_scan + args.interval)
                        elif outage:  # T-552: until = the next probe
                            put_state("paused", why="API unreachable", until=outage["next"])
                        elif limit_wait:
                            put_state("paused", why="usage limit", until=paused)
                        elif battery_wait:
                            put_state("paused", why="battery", until=None)
                        elif held_by_cap:
                            put_state("paused", why="cap", until=st["frees"])
                        else:
                            put_state("running")
                        next_beat = time.monotonic() + args.interval
                    elif time.monotonic() >= next_beat:  # a heartbeat between scans (a long limit wait)
                        put_state()
                        next_beat = time.monotonic() + args.interval
                    scan = False
                    awake.want(bool(running))  # up with the first running slot, down with the last
                    if running and time.monotonic() >= next_dim:
                        # T-418: the hold keeps a closed-lid device working and its panel lit; sleep
                        # it (again each DIM_EVERY, so a spurious wake doesn't leave it on). An
                        # external display means clamshell mode — a watched screen — so it stays.
                        next_dim = time.monotonic() + _awake.DIM_EVERY
                        if _awake.lid_closed() and _awake.external_display() is False:
                            _awake.display_sleep()
                            if not dim_said:
                                print("  lid      closed: the display sleeps while workers run", flush=True)
                                dim_said = True
                        else:
                            dim_said = False
                    # nothing running means no worker can file a follow-up now, and the scan above has launched any ready
                    # budget_cap ends a run that isn't --watch; --watch waits for its spend to free up
                    over = stopping or launched >= args.max or (held_by_cap and not args.watch)
                    # drain: work held by a usage limit keeps the run alive until the reset. A limit that
                    # holds nothing doesn't. A scan that couldn't look (no sync, low battery) still waits.
                    waiting = (args.drain and not stopping and not held_by_cap
                               and (bool(limited_until) or bool(codex_waiting) or bool(claude_waiting)
                                    or (limit_wait and bool(unsynced or battery_wait))))
                    if not running and (not args.watch or over) and not waiting:
                        break
                    if running:
                        finished, _ = wait(running, timeout=tick, return_when=FIRST_COMPLETED)
                    else:
                        time.sleep(tick)  # a signal handler returns here; stops is read next pass
                        finished = ()
                    for f in finished:
                        tid = running.pop(f)
                        # its hold went as it ended (slot()): a scan budget_cap held looks again (T-509)
                        scan = scan or held_by_cap
                        if tid in ("learn", "prep"):
                            res = f.result()
                            with live_lock:
                                (learns if tid == "learn" else preps).append(res)
                            scan = helper_interrupted(res) or scan
                            continue
                        if tid.startswith("finish "):
                            res = f.result()
                            interrupted = helper_interrupted(res)
                            with live_lock:
                                finishes.append(res)
                                live.pop(tid, None)
                            with flock:
                                factive.discard(tid[7:])
                                if interrupted:
                                    fattempt.pop(tid[7:], None)
                            scan = scan or interrupted
                            continue
                        if tid.startswith("diagnose "):
                            res = f.result()
                            with live_lock:
                                diags.append(res)
                            helper_interrupted(res)
                            # one that ran may have put its task back to ready: a scan relaunches it. One the
                            # cap held waits for the interval's scan, so it can't resubmit every tick
                            scan = scan or bool(res.get("log"))
                            continue
                        if tid.startswith("E-"):  # a breakdown
                            res = f.result()
                            with live_lock:
                                breaks.append(res)
                            if helper_interrupted(res):
                                broken.discard(tid)
                            elif res.get("verdict") != "done" and _limits.unreachable_text(res.get("reason")):
                                broken.discard(tid)  # an API outage, not the epic's: this run tries again (T-552)
                                trip(res["reason"])
                            scan = True
                            continue
                        try:
                            res = f.result()
                        finally:
                            with _gitops.state_lock("dispatch"):
                                worker_locks.pop(tid).close()
                                active.pop(tid, None)
                            drop_pick(tid)
                        with live_lock:  # the cost moves from live to results in one step
                            results.append(res)
                            live.pop(tid, None)
                        if res[1] == "done":
                            interrupted = helper_interrupted(res[3])
                        else:
                            interrupted = False
                        if res[1] == OFFLINE:  # T-552: back at ready; a scan after a probe that answers relaunches it
                            tried.discard(tid)
                            off = res[3].get("offline") or {}
                            if not off.get("held"):  # a step the pause held back says nothing new about the API
                                if off.get("cli") == "codex":
                                    codex_backoff(off.get("text") or res[2])
                                else:
                                    trip(off.get("text") or res[2])
                        elif res[3].get("cost"):
                            backoff = 0.0  # its calls reached the API: the next outage's probes start at --interval
                        if res[1] == "done" and not interrupted and res[3].get("cli") == "codex":
                            codex_attempts, codex_retry = 0, 0.0
                        if res[1] == "limited":
                            tried.discard(tid)  # its mark holds it until the reset; a scan after it resumes it
                            if (res[3].get("limited") or {}).get("cli") == "codex":
                                codex_reset = max(codex_reset, res[3]["resets_at"])
                                scan = True
                                continue
                            claude_limit(res[3].get("resets_at", 0))
                        scan = True
                        if args.watch and res[1] == "done":
                            _breakdown.obsidian_write_back()
                    if (args.watch or running or waiting) and time.monotonic() >= next_scan:
                        scan = True
        except BaseException as err:
            put_state("stopped", why=f"crashed: {type(err).__name__}: {err}"[:300])
            raise
        finally:
            with _gitops.state_lock("dispatch"):
                for marker in worker_locks.values():
                    marker.close()
            awake.release()  # normal end, --stop and a crash; a SIGKILL ends the helper by its pid binding
            signal.signal(signal.SIGINT, old_handler)
        stopped = bool(stops)
        # the pool is done, so no call runs beside the last learn job's or the journal's: each may
        # have all that's left (T-509)
        if (not stopped and not reloading and not battery_wait and learn_due()
                and tier_ready(_config.HELPERS["learn"], "learn")):
            # the run's incidents, as proposed harden tasks (learn = true); a slot of its own, held awake
            awake.want(True)
            try:
                learns.append(learn_job())
            finally:
                awake.release()
        put_state("stopped", **(
            {"why": "--stop" if standing else "Ctrl-C"} if stopped
            else {"why": "reload: ergon/ changed"} if reloading else {"why": "cap"} if held_by_cap
            else {"why": "API unreachable"} if outage
            else {"why": "usage limit", "until": paused} if paused > time.time()
            else {"why": "--max reached"} if launched >= args.max
            else {"why": "battery"} if battery_wait else {"why": "drained"}))
    for tid, why in sorted(skipped.items()):
        print(f"  skipped  {tid}  {why}")
    # T-821: this run's calls, read back from their window_call rows (limits.since)
    used = lambda *kinds: _limits.since(started_at, kinds=kinds)
    if results:
        tasks_use, reviews_use = used("worker", "fix", "reader", "review"), used("review")
        done = sum(r[1] == "done" for r in results)
        held = sum(r[1] == "review" for r in results)
        asking = sum(r[1] == "asking" for r in results)
        limited = sum(r[1] == "limited" for r in results)
        closed = sum(r[1] == "closed" for r in results)  # T-507: a human closed it while it ran
        offline = sum(r[1] == OFFLINE for r in results)
        print(f"\n{done}/{len(results)} done" + (f", {held} awaiting your accept" if held else "")
              + (f", {asking} asking you a question" if asking else "")
              + (f", {limited} stopped by the usage limit" if limited else "")
              + (f", {offline} back to ready after an API outage" if offline else "")
              + (f", {closed} closed by you while running (nothing landed)" if closed else "")
              + f", {_limits.text(tasks_use)}" + (f" (reviews {_limits.text(reviews_use)} of it)" if reviews_use else "")
              + f". Logs in {_config.RUNS.relative_to(_config.HOME)}/")
        if tasks_use:
            print("by provider and model:\n" + "\n".join(_limits.lines(tasks_use, "  ")))
        filed = [f for r in results for f in r[3].get("filed", [])]
        outcome = {r[0]["id"]: r[1] for r in results}
        now = _tasks.load(_config.ITEMS)
        worked = [f"{fid} ({outcome[fid]})" for fid, s in filed if s == "ready" and fid in outcome]
        left = [fid for fid, s in filed if s == "ready" and fid not in outcome]
        for label, ids in (("auto-approved, worked this run", worked), ("auto-approved, left ready", left),
                           ("proposed, need your approval",
                            [fid for fid, s in filed if s == "proposed" and now.get(fid, {}).get("status") == "proposed"])):
            if ids:
                print(f"{len(ids)} {label}: {', '.join(ids)}")
    _breakdown.obsidian_write_back()
    if breaks:
        filed = [i for b in breaks for i, _ in b["filed"]]
        refused = sum(len(b["refused"]) for b in breaks)
        print(f"\n{len(breaks)} breakdown(s), {_limits.text(used('breakdown'))}: "
              f"{len(filed)} task(s) proposed" + (f" ({', '.join(filed)})" if filed else "")
              + (f", {refused} block(s) refused" if refused else "")
              + ". `ergon review` lists them for your approval")
        for b in breaks:
            if b["verdict"] != "done":
                if b.get("asked"):
                    print(f"  breakdown {b['epic']} {b['verdict']}: {b['reason']}. Dispatch runs it again once "
                          f"{' and '.join(b['asked'])} {'is' if len(b['asked']) == 1 else 'are'} filled in the brief; "
                          f"`ergon breakdown {b['epic']}` does now")
                else:
                    print(f"  breakdown {b['epic']} {b['verdict']}: {b['reason']}. Dispatch won't run it again; "
                          f"`ergon breakdown {b['epic']}` does")
    if preps:
        wrote = sorted({i for x in preps for st in x["steps"].values() for i in (st.get("wrote") or {})})
        warned = sum(len(x["warnings"]) for x in preps)
        print(f"\n{len(preps)} prep run(s), {_limits.text(used('prep'))}: "
              + (f"wrote {', '.join(wrote)}" if wrote else "wrote nothing")
              + (f", {warned} warning(s)" if warned else "") + ". `ergon prep --dry-run` lists what is still stale")
    if diags:
        ran = [x for x in diags if x.get("log")]  # a diagnosis the cap held never ran: it has no log
        failed = [x["id"] for x in ran if not x["ok"]]
        if ran:
            print(f"\n{len(ran)} diagnosis(es), {_limits.text(used('diagnose'))}: " + "; ".join(
                [", ".join(f"{x['id']} next: {x['next']}" for x in ran if x["ok"])]
                + ([f"failed: {', '.join(failed)} (the next dispatch tries again; `ergon diagnose T-ID` now)"]
                   if failed else [])).lstrip("; ") + ". `ergon review` lists each block's next step")
    if stopped:
        print("\ninterrupted: stopped launching" + ("; killed running workers" if _runner.KILL_ALL.is_set() else ""))
    if battery_wait:
        print(f"\npaused by low battery ({battery_wait[0]}%, discharging): launched nothing more. "
              "The next `ergon dispatch` once it charges or reaches "
              f"{_awake.BATTERY_LOW}% goes on")
    if outage and not args.dry_run:  # T-552
        waits = parked_offline(_tasks.load(_config.ITEMS))
        print(f"\npaused: dispatch can't reach the API ({outage['text']}), so it launched nothing more"
              + (f". Back at ready with their branches: {', '.join(waits)}; the next `ergon dispatch` probes the API "
                 "first and carries them on once it answers" if waits
                 else ". The next `ergon dispatch` goes on"))
    held_back = sorted(i for i, t in _tasks.load(_config.ITEMS).items()
                       if _tasks.limited(t) and not _claims.parked_elsewhere(t)) if paused else []
    if held_back:
        print(f"\npaused by the 5-hour limit until {_limits.clock(paused)}: {', '.join(held_back)}. "
              "The next `ergon dispatch` at or after then resumes them")
    st = pstate(pending=True) if not args.dry_run else None
    if st and not st["ok"]:
        print(f"\n{_budget.cap_line(st)}. Not launched: "
              + (", ".join(t["id"] for t in eligible(_tasks.load(_config.ITEMS))) or "none"))
    tasks = _tasks.load(_config.ITEMS)
    yours = [t for t in tasks.values() if t["tier"] == "human" and t["status"] == "ready" and _tasks.deps_done(t, tasks)]
    if yours:
        print(f"\nREADY FOR YOU ({len(yours)} human-tier)")
        for t in sorted(yours, key=lambda t: _tasks.id_key(t["id"])):
            print(_tasks.line(t, tasks))
    waiting = [t for t in tasks.values() if _tasks.is_asking(t)]
    if waiting:
        print(f"\nAWAITING YOUR ANSWER ({len(waiting)}): `ergon answer <ID>` (human only) answers and requeues one")
        for t in sorted(waiting, key=lambda t: _tasks.id_key(t["id"])):
            print(_tasks.line(t, tasks))
    held = [t for t in tasks.values() if t["status"] == "review"]
    if held:
        print(f"\nAWAITING YOUR ACCEPT ({len(held)}): `ergon accept <ID>` lands one, "
              "`ergon reject <ID> --reason R` sends it back")
        for t in sorted(held, key=lambda t: _tasks.id_key(t["id"])):
            print(_tasks.line(t, tasks))
    if reloading and not stopped:  # T-524: a --stop meanwhile wins; else the supervisor starts the next loop
        print("\nreload: ergon/ changed and running work finished: this loop exits for one on the new code",
              flush=True)
        raise SystemExit(_standing.STANDING_RELOAD)
