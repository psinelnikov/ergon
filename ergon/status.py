"""<state>/runs/dispatch/status.json: what dispatch is doing now (T-330)."""
import json
import os
import time

from . import config as _config


# ---------- <state>/runs/dispatch/status.json: what dispatch is doing now (T-330) ----------
# In a folder of its own, as grade.write_record's records are: `ergon stats` (report.aggregate_stats)
# reads every runs/*.json as a worker's log and would count it as an unmatched one. One JSON heartbeat, rewritten atomically (a temp file, then a rename, as grade.write_record does)
# at each scan and every --interval between them, and once more on exit. It holds only the latest
# state: no history of past pauses. Invariants: a live dispatch rewrites `beat` at least every
# `interval` seconds, so a reader treats a file whose pid is gone or whose `beat` is older than
# STATUS_STALE intervals as stopped (a crash, kill -9 or reboot never writes `stopped` itself).
# One dispatch at a time writes it (a second one in the same checkout overwrites it).
STATUS_STALE = 5  # intervals without a beat before dispatch_status() calls the file stale
STATUS_KINDS = ("workers", "reviews", "breakdowns", "learn", "prep", "diagnose")


def status_path():
    return _config.RUNS / "dispatch" / "status.json"


def write_status(rec):
    """Write `rec` to <state>/runs/dispatch/status.json atomically. A failure only warns: the status file
    must never stop a dispatch."""
    path = status_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(rec, indent=1, ensure_ascii=False) + "\n")
        tmp.replace(path)
    except OSError as err:
        print(f"  warning: couldn't write {path.name} ({err})", flush=True)


def pid_alive(pid):
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # it exists, as another user's
        return True
    except OSError:
        return False
    return True


def dispatch_status(now=None):
    """dispatch/status.json as a reader should take it: the file's dict, with `state` "stopped" and `why`
    set when no dispatch is behind it any more (its pid is gone, or its beat is older than
    STATUS_STALE x its interval); {"state": "stopped", "why": "never ran"} with no file."""
    now = time.time() if now is None else now
    try:
        rec = json.loads(status_path().read_text())
    except (OSError, ValueError):
        rec = None
    if not isinstance(rec, dict):
        return {"state": "stopped", "why": "never ran"}
    if rec.get("state") == "stopped":
        return rec
    beat = rec.get("beat")
    interval = rec.get("interval") if isinstance(rec.get("interval"), (int, float)) else 30
    if not pid_alive(rec.get("pid")):
        return dict(rec, state="stopped", why=f"its process ({rec.get('pid')}) is gone", was=rec.get("state"))
    if not isinstance(beat, (int, float)) or now - beat > STATUS_STALE * max(interval, 1):
        return dict(rec, state="stopped", why="no heartbeat for over "
                    f"{STATUS_STALE} intervals ({STATUS_STALE * max(interval, 1):g}s)", was=rec.get("state"))
    return rec
