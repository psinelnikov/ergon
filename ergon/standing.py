"""`ergon dispatch --standing`: a detached, single-instance --watch (T-332)."""
import datetime
import fcntl
import hashlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import budget as _budget
from . import config as _config
from . import runner as _runner
from . import gates as _gates
from . import history as _history
from . import limits as _limits
from . import status as _status


# ---------- `ergon dispatch --standing`: a detached, single-instance --watch (T-332) ----------
# Three processes. The launcher (`--standing`, in the person's terminal) takes the checkout's lock,
# starts the supervisor in a session of its own (setsid, so closing the terminal sends it no SIGHUP)
# with its output going to <state>/runs/dispatch-<time>.log, and returns. The supervisor holds the
# lock for its whole life and runs the loop, `dispatch --watch` with [standing]'s jobs, interval and
# budget, as a child; it restarts a loop that crashed, after a backoff that doubles each time, until
# `restarts` crashes in a row, and writes each restart to dispatch/status.json. `--stop` sends the
# supervisor SIGINT, which it hands on to the loop, whose own handler stops launching and lets
# running workers finish (a second --stop kills them, as a second Ctrl-C does).
# Invariants:
# - One per checkout: the lock is an flock on <state>/runs/dispatch/standing.lock. The launcher takes
#   it and hands the same open file to the supervisor (pass_fds), so there is no window in which it is
#   free; it is released only when the supervisor exits (the kernel drops it with the last descriptor,
#   whatever the exit). The loop and its workers never inherit it (close_fds), so a worker outliving
#   the supervisor can't keep a new start out. The lock file's content ({"pid", "log", "started"}) only
#   tells a refused start, --stop and --status whom to name; holding the lock is what counts.
# - A crash is a loop that dies by a signal or ends with STANDING_CRASH (an uncaught Exception in the
#   loop). A loop that exits otherwise (a refusal, a cap that ends a --watch, --max) is not restarted:
#   it would only refuse again. A loop that ran STANDING_STABLE seconds before crashing starts the count
#   of crashes in a row afresh, so a one-off crash a week later is restarted too.
# - It uses the rolling cap from history across restarts. A person starts it with settings from [standing].
# - New code (T-524): a loop whose package (the folder _ergon_argv() runs: for ergon's own checkout, an
#   editable install, that is trunk's ergon/, which landing merges into) changed on disk since it started
#   launches nothing more, lets running work finish, then exits STANDING_RELOAD, and the supervisor
#   starts the next loop at once: no backoff, no crash counted. "Changed" is code_fingerprint(), the
#   package's .py files, which the supervisor takes before it starts the loop and hands it in CODE_ENV;
#   so it is never newer than the code the loop loaded, and a change that lands while the loop starts
#   costs one reload more, never a missed one. A new loop that won't run (a broken commit to ergon/)
#   ends the standing dispatch, as any loop that exits before it runs does, and status.json says it
#   followed a reload. The supervisor itself keeps the code it started with: it only starts loops,
#   and the loop is what launches workers and sets up their sandbox.
STANDING_CRASH = 70  # the loop's exit code for an uncaught exception (EX_SOFTWARE)
STANDING_RELOAD = 75  # the loop's exit code when its code changed on disk: restart it at once (EX_TEMPFAIL)
CODE_ENV = "ERGON_STANDING_CODE"  # the code_fingerprint() the supervisor took before starting the loop
STANDING_STABLE = 600  # seconds a loop runs before its crash no longer counts as one in a row
STANDING_BACKOFF_MAX = 3600  # seconds: the longest wait before a restart


def standing_lock_path():
    return _config.RUNS / "dispatch" / "standing.lock"


def _ergon_argv():
    """How to run this ergon again: the package's folder as a script, as the plugin hooks do."""
    return [sys.executable, str(Path(__file__).resolve().parent)]


def code_fingerprint(root=None):
    """A sha256 of the package's .py files as they are on disk now (each one's path and content, in
    order): what a process started from _ergon_argv() loads. None when one can't be read (say, mid-write),
    so a caller tries again later rather than taking it for a change."""
    root = Path(root) if root else Path(__file__).resolve().parent
    h = hashlib.sha256()
    try:
        for p in sorted(root.rglob("*.py")):
            data = p.read_bytes()
            h.update(f"{p.relative_to(root).as_posix()}\0{len(data)}\0".encode() + data)
    except OSError:
        return None
    return h.hexdigest()


def _write_lock_info(fd, info):
    os.ftruncate(fd, 0)
    os.pwrite(fd, (json.dumps(info) + "\n").encode(), 0)


def standing_holder():
    """The standing dispatch running in this checkout, as its lock file names it ({"pid", "log",
    "started"}, or {} while one is starting), or None when nothing holds the lock."""
    path = standing_lock_path()
    try:
        fd = os.open(path, os.O_RDWR)
    except FileNotFoundError:
        return None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            try:
                info = json.loads(path.read_text() or "{}")
            except (OSError, ValueError):
                info = {}
            return info if isinstance(info, dict) else {}
        fcntl.flock(fd, fcntl.LOCK_UN)  # free: nothing runs (we only looked)
        return None
    finally:
        os.close(fd)


def _standing_passthrough(args):
    """The run options a standing dispatch hands on to its loop: what to run and how. jobs, interval
    and budget come from [standing]."""
    out = []
    for flag, v in (("--tier", args.tier), ("--epic", args.epic), ("--ids", args.ids), ("--max", args.max)):
        if v is not None:
            out += [flag, str(v)]
    out += ["--permission-mode", args.permission_mode, "--timeout", str(args.timeout),
            "--until-done", str(args.until_done or 0)]
    return out + (["--escalate"] if args.escalate else [])


def standing_start(args):
    """`ergon dispatch --standing`: take the lock, start the supervisor detached, return."""
    if _gates.in_agent_shell():
        raise SystemExit("refused: running inside an agent shell. A standing dispatch runs unattended and "
                         "spends on its own, so a person starts it from their own terminal.")
    if _config.BUDGET_ERROR:
        raise SystemExit(f"refused: {_config.BUDGET_ERROR}")
    given = [f for f, v in (("--jobs", args.jobs), ("--interval", args.interval), ("--budget", args.budget),
                            ("--budget-total", args.budget_total)) if v is not None]
    if given:
        raise SystemExit(f"--standing doesn't take {', '.join(given)}: jobs, interval and budget come from "
                         f"[standing] in {_config.CONFIG_FILE}")
    if args.dry_run:
        raise SystemExit("--standing and --dry-run don't combine")
    if _config.REPO != _config.HOME:
        raise SystemExit(f"run dispatch from the main checkout ({_config.HOME})")
    path = standing_lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        info = standing_holder() or {}
        if not info.get("pid"):
            raise SystemExit("refused: another standing dispatch is starting or stopping in this checkout; "
                             "try again in a moment")
        raise SystemExit(f"refused: a standing dispatch already runs in this checkout: pid {info['pid']}, "
                         f"log {info.get('log')}. `ergon dispatch --stop` stops it, `--status` says what it does")
    if getattr(args, "foreground", False):
        return _standing_foreground(args, fd)
    try:
        log = _config.RUNS / f"dispatch-{datetime.datetime.now():%Y%m%d-%H%M%S}.log"
        rel = str(log.relative_to(_config.HOME))
        _write_lock_info(fd, {"pid": None, "log": rel, "started": time.time()})
        with open(log, "ab") as out:
            p = subprocess.Popen(_ergon_argv() + ["dispatch", "--standing-role", "supervisor",
                                                  "--standing-lock-fd", str(fd)] + _standing_passthrough(args),
                                 cwd=_config.HOME, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                 start_new_session=True, pass_fds=(fd,),
                                 env=dict(os.environ, PYTHONUNBUFFERED="1"))
        _write_lock_info(fd, {"pid": p.pid, "log": rel, "started": time.time()})
    finally:
        os.close(fd)  # the supervisor holds the lock through its own descriptor of the same open file
    sc = _config.STANDING
    print(f"standing dispatch started: pid {p.pid}, log {rel}\n"
          f"  jobs {sc['jobs']}, every {sc['interval']:g}s, "
          + f"budget_cap {_budget.cap_text(_config.BUDGET_CAP)}"
          + ("" if _config.BUDGET_CAP == _config.CAP_OFF else " per window")
          + (f", standing budget {_budget.cap_text(sc['budget'])}" if sc["budget"] else "")
          + f"; a crashed loop restarts up to {sc['restarts']} "
          f"time{'' if sc['restarts'] == 1 else 's'} in a row\n"
          f"  `ergon dispatch --status` says what it does, `ergon dispatch --stop` stops it", flush=True)


def _standing_foreground(args, fd):
    """`--standing --foreground` (T-333): what a login unit runs. The same lock, log and supervisor as
    --standing, in this process: no detaching, since the service manager does that and restarts it.
    Invariants: this process holds the lock through `fd` for its whole life (never closed here), names
    itself in the lock file as the supervisor, and writes its output to a fresh
    <state>/runs/dispatch-<time>.log as --standing does, so --stop, --status and the board see a
    standing dispatch like any other. It exits 0 only after a --stop (or the service manager's stop), so
    a restart policy of "on failure" restarts it after a crash, a refusal or a give-up, never a stop."""
    log = _config.RUNS / f"dispatch-{datetime.datetime.now():%Y%m%d-%H%M%S}.log"
    rel = str(log.relative_to(_config.HOME))
    _write_lock_info(fd, {"pid": os.getpid(), "log": rel, "started": time.time()})
    print(f"standing dispatch (foreground, pid {os.getpid()}): log {rel}", flush=True)  # to the unit's own log
    sys.stdout.flush()
    sys.stderr.flush()
    out = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    os.dup2(out, 1)  # this process and the loops it starts write to the log, as a detached one does
    os.dup2(out, 2)
    os.close(out)
    os.environ["PYTHONUNBUFFERED"] = "1"
    args.standing_lock_fd = fd
    return standing_supervise(args)


def standing_stop(args):
    """`ergon dispatch --stop`: SIGINT to the standing dispatch, which finishes running workers, then exits."""
    if _gates.in_agent_shell():
        raise SystemExit("refused: running inside an agent shell. A person stops a standing dispatch.")
    info = standing_holder()
    if info is None:
        print("no standing dispatch runs in this checkout")
        return
    pid = info.get("pid")
    if not _status.pid_alive(pid):
        raise SystemExit("a standing dispatch holds the lock but its lock file names no live pid yet; "
                         "try again in a moment")
    os.kill(pid, signal.SIGINT)
    print(f"stopping the standing dispatch (pid {pid}): it launches nothing more, lets running workers finish, "
          f"then exits; a second --stop kills them and marks them blocked. Log {info.get('log')}; "
          f"`ergon dispatch --status` says when it has stopped")


def standing_status(args):
    """`ergon dispatch --status`: dispatch_status() (status.json as a reader takes it), in lines."""
    rec, info = _status.dispatch_status(), standing_holder()
    when = lambda t: _limits.clock(t) if isinstance(t, (int, float)) else "-"
    head = f"dispatch: {rec.get('state')}"
    if rec.get("why"):
        head += f" ({rec['why']}" + (f", was {rec['was']}" if rec.get("was") else "") + ")"
    if rec.get("until"):
        head += f" until {when(rec['until'])}"
    print(head)
    if rec.get("mode"):
        print(f"  {rec['mode']}, pid {rec.get('pid')}, started {when(rec.get('started'))}, last scan "
              f"{when(rec.get('last_scan'))}, beat {when(rec.get('beat'))}, every {rec.get('interval')}s")
    if isinstance(rec.get("started"), (int, float)) and isinstance(rec.get("pid"), int):
        # T-821: the run's calls, read back from their window_call rows by its pid
        from . import tasks as _tasks
        rows = _history.read()
        kinds = _limits.by([r for r in rows if r.get("event") == "window_call"
                            and r.get("call") in _limits.since_calls(rec["started"], pid=rec["pid"], rows=rows)],
                           _tasks.status_kind)
        parts = "; ".join(f"{k}: {_limits.text(kinds[k])}" for k in _status.STATUS_KINDS if k in kinds)
        print(f"  used {_limits.text(_limits.add(*kinds.values()))} this run" + (f" ({parts})" if parts else "")
              + ("" if rec.get("cap_left") is None else f"; cap left {rec['cap_left']:.1f}% of the tightest window"))
    if rec.get("restarts"):
        print(f"  restarted {rec['restarts']} time(s) after a crash")
    if rec.get("code_changed") and rec.get("state") != "stopped":  # T-524: it runs older code than ergon/'s
        print(f"  ergon/ changed at {when(rec['code_changed'])}, after this run started: " + (
            "it launches nothing more and restarts on the new code once running work finishes"
            if rec.get("mode") == "standing" else
            "it keeps the code it started with; stop it and start it again to load the new code"))
    if info is not None:
        print(f"  standing: pid {info.get('pid')}, log {info.get('log')}")


def standing_supervise(args):
    """The detached supervisor: hold the lock (inherited from the launcher) and run the loop, restarting
    it after a crash with a doubling backoff, at most [standing] restarts times in a row."""
    # The role flag is hidden, not secret: run by hand it must not skip what --standing checks, and it
    # must hold this checkout's lock, so it can't become a second standing dispatch either.
    if _gates.in_agent_shell():
        raise SystemExit("refused: running inside an agent shell. A person starts a standing dispatch.")
    fd = args.standing_lock_fd  # kept open for this process's life: it is the lock
    try:
        st, want = os.fstat(fd), os.stat(standing_lock_path())
        if (st.st_dev, st.st_ino) != (want.st_dev, want.st_ino):
            raise OSError("not the lock file")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # already ours (the launcher's open file): a no-op
        os.set_inheritable(fd, False)  # pass_fds made it inheritable: no git or child of ours may keep the lock (T-907)
    except (OSError, TypeError) as err:
        raise SystemExit(f"refused: --standing-role supervisor runs only as --standing starts it ({err})")
    sc, me = _config.STANDING, os.getpid()
    info = {}
    try:
        info = json.loads(os.pread(fd, 4096, 0) or b"{}")
        _write_lock_info(fd, dict(info, pid=me))
    except (OSError, ValueError):
        pass
    stop, child = threading.Event(), [None]

    def on_sigint(signum, frame):  # --stop: hand it on; the loop's own handler lets workers finish
        stop.set()
        c = child[0]
        if c is not None and c.poll() is None:
            c.send_signal(signal.SIGINT)
    signal.signal(signal.SIGINT, on_sigint)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)  # no terminal to lose, but never die of one
    if getattr(args, "foreground", False):  # T-333: launchd stops a unit with SIGTERM; take it as --stop
        signal.signal(signal.SIGTERM, on_sigint)

    def put(rec, **fields):
        """Rewrite status.json as this supervisor's: the loop's last record (its spend, its start) with
        this pid and beat, and `fields` for its state."""
        keep = {k: v for k, v in rec.items() if k not in ("state", "why", "until", "was")}
        _status.write_status({"mode": "standing", "interval": sc["interval"], **keep, "pid": me, "beat": time.time(),
                      "restarts": restarts, **fields})

    def last(pid):
        """The loop's last record, if `pid` wrote it."""
        try:
            rec = json.loads(_status.status_path().read_text())
        except (OSError, ValueError):
            return {}
        return rec if isinstance(rec, dict) and rec.get("pid") == pid else {}
    print(f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S} standing dispatch: supervisor pid {me}, jobs {sc['jobs']}, "
          f"interval {sc['interval']:g}s, up to {sc['restarts']} restart(s) in a row after a crash", flush=True)
    restarts, in_row, rc, reloaded = 0, 0, 0, False
    while not stop.is_set():
        argv = (_ergon_argv() + ["dispatch", "--watch", "--standing-role", "loop", "--standing-restarts", str(restarts),
                                 "--jobs", str(sc["jobs"]), "--interval", str(sc["interval"])]
                + (["--budget", _budget.cap_text(sc["budget"])] if sc["budget"] else []) + _standing_passthrough(args))
        began = time.monotonic()
        fp = code_fingerprint()  # T-524: taken before the loop reads its code, so never newer than it
        child[0] = subprocess.Popen(argv, cwd=_config.HOME, stdin=subprocess.DEVNULL,  # output: this log
                                    env=dict(os.environ, **({CODE_ENV: fp} if fp else {})),
                                    # T-604: an ignored signal survives exec, so without this the loop, its workers
                                    # and their gates would all start with SIGHUP ignored; only the supervisor does
                                    preexec_fn=lambda: signal.signal(signal.SIGHUP, signal.SIG_DFL))
        if stop.is_set():  # a --stop that came while it started
            child[0].send_signal(signal.SIGINT)
        rc = child[0].wait()
        rec = last(child[0].pid)
        if stop.is_set():
            if rec.get("state") != "stopped" or rec.get("why") != "--stop":
                put(rec, state="stopped", why="--stop")
            rc = 0
            break
        if rc == STANDING_RELOAD:  # T-524: its code changed on disk and its work finished: the next loop loads it
            in_row, reloaded = 0, True
            print(f"{datetime.datetime.now():%H:%M:%S} standing dispatch: ergon/ changed; the loop restarts "
                  f"on the new code", flush=True)
            put(rec, state="paused", why="restarting the loop on ergon/'s new code")
            continue
        if not (rc == STANDING_CRASH or rc < 0):  # it ended on its own: a refusal or a cap would only repeat
            if rec.get("state") != "stopped":
                put(rec, state="stopped", why=f"the loop exited ({rc}) before it ran"
                    + (", after a restart on ergon/'s new code" if reloaded else "")
                    + f": see {info.get('log', 'the log')}")
            break
        why = rec.get("why") if str(rec.get("why", "")).startswith("crashed") else (
            f"crashed: killed by {signal.Signals(-rc).name}" if rc < 0 else f"crashed: exit {rc}")
        in_row = 1 if time.monotonic() - began >= STANDING_STABLE else in_row + 1
        if in_row > sc["restarts"]:
            put(rec, state="stopped", why=f"{why}; {in_row} crash(es) in a row, past restarts = {sc['restarts']}: "
                                         f"not restarted")
            print(f"{datetime.datetime.now():%H:%M:%S} standing dispatch: the loop {why}; {in_row} in a row, "
                  f"not restarted (restarts = {sc['restarts']})", flush=True)
            rc = 1
            break
        delay = min(sc["backoff"] * 2 ** (in_row - 1), STANDING_BACKOFF_MAX)
        print(f"{datetime.datetime.now():%H:%M:%S} standing dispatch: the loop {why}; restart {in_row} of "
              f"{sc['restarts']} in {delay:g}s", flush=True)
        until = time.time() + delay
        while not stop.is_set() and time.time() < until:  # beat while it waits, so readers don't call it stale
            put(rec, state="paused", why=f"restarting after a crash ({in_row}/{sc['restarts']}): {why}", until=until)
            stop.wait(min(sc["interval"], max(until - time.time(), 0)))
        if stop.is_set():
            put(rec, state="stopped", why="--stop")
            rc = 0
            break
        restarts += 1
    if child[0] is None:  # a --stop before the first loop started
        put({}, state="stopped", why="--stop")
    print(f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S} standing dispatch: supervisor exits", flush=True)
    if rc:
        raise SystemExit(rc if rc > 0 else 1)
