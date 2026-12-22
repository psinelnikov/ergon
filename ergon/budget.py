"""Apply one rolling percentage cap to each window of a provider."""
import fcntl
import os
import time
from contextlib import contextmanager
from contextvars import ContextVar
from uuid import uuid4

from . import config as _config
from . import history as _history
from . import runner as _runner


dispatch_args = ContextVar("dispatch_args", default=None)
SPANS = {"5h": 5 * 3600, "7d": 7 * 24 * 3600}


def call_budget(args):
    values = [getattr(args, name, None) for name in ("budget", "budget_total")]
    return min((v for v in values if v is not None), default=None)


def amount(budget=None):
    if _config.BUDGET_ERROR:
        return 0.0
    cap = _config.BUDGET_CAP or 20.0
    if budget is None:
        return cap
    return min(cap, budget) if any(k in getattr(_config, "CFG", {}) for k in ("budget_cap", "budget_call")) else budget


def cap_text(cap):
    """A cap as --budget and the config file take it: "20%" or "off"."""
    return "off" if cap == _config.CAP_OFF else f"{cap:g}%"


def cap_state(provider="claude", budget=None, rows=None, now=None, *, pending=True):
    """Use the last row of each reservation, over each window's own rolling span.

    The scheduler can ignore its own process's holds to queue jobs. The runner always counts them.
    An unfinished call holds the full allowance even if a later run raises the cap.
    With the cap off, `left` stays CAP_OFF in every window, so `ok` is always true. Spent points are
    still counted, so a cap set later sees them.
    """
    now = time.time() if now is None else now
    rows = _history.read() if rows is None else rows
    calls = {r["call"]: r for r in rows if r.get("event") == "window_call"
             and r.get("provider") == provider and "call" in r}
    cap = amount(budget)
    off = cap == _config.CAP_OFF
    windows = {}
    for name, span in SPANS.items():
        entries = []
        spent = 0.0
        pending_until = 0
        for row in calls.values():
            at = row.get("ended")
            if at is None:
                if not pending and row.get("pid") == os.getpid():
                    continue
                pending_until = max(pending_until, row["deadline"] + span)
                continue
            if at + span > now:
                points = row["points"][name]
                entries.append((at + span, points))
                spent += points
        free, rest = None, spent
        for expires, points in sorted(entries):
            if cap - rest >= 1:
                break
            rest -= points
            free = expires
        held = max(0, cap - spent) if pending_until > now else 0
        if pending_until > now:
            free = max(free or 0, pending_until)
        windows[name] = {"spent": spent, "held": held, "frees": free,
                         "left": cap if off else max(0, cap - spent - held)}
    left = min(w["left"] for w in windows.values())
    return {"provider": provider, "cap": cap, "off": off, "windows": windows, "left": left, "ok": left >= 1,
            "error": _config.BUDGET_ERROR,
            "frees": (max(w["frees"] or 0 for w in windows.values()) or None) if cap and not off else None}


def cap_line(st):
    if st.get("error"):
        return st["error"]
    if st["off"]:
        spent = ", ".join(f"{name} spent {w['spent']:.1f}%" for name, w in st["windows"].items())
        return f"budget_cap off ({st['provider']}, rolling): {spent}"
    windows = ", ".join(f"{name} spent {w['spent']:.1f}%, "
                        + (f"held {w['held']:.1f}%, " if w["held"] else "") + f"left {w['left']:.1f}%"
                        for name, w in st["windows"].items())
    return f"budget_cap {st['cap']:g}% per window ({st['provider']}, rolling): {windows}"


class Refused(Exception):
    def __init__(self, message, resets_at=None):
        super().__init__(message)
        self.resets_at = resets_at


class CapExhausted(Refused):
    """The rolling cap has less than one point left."""


def verify(provider, snapshot, st):
    if not snapshot:
        raise Refused(f"{provider} reports no verified usage window")
    if not st["ok"]:
        raise (Refused if st.get("error") else CapExhausted)(cap_line(st), st["frees"])
    for name, win in snapshot.items():
        if win["used"] > 99:
            raise Refused(f"{provider} has less than one point left in its {name} window", win["reset"])


RESET_JITTER = 60  # seconds: Codex 0.178.0 moves one window's resets_at by a second or two


def _started_idle_window(name, old, new, read_at):
    """An idle window reports 0 used and a reset one span after the read. The call that starts it
    moves that reset later, by less than a span. A later move of a full span is a second window."""
    span = SPANS[name]
    return (read_at is not None and old["used"] == 0
            and abs(old["reset"] - (read_at + span)) <= RESET_JITTER
            and 0 < new["reset"] - old["reset"] < span - RESET_JITTER)


def consumption(before, after, read_at=None):
    """Missing data or a reset charges the worst case for that window. A reset time that moved by
    up to RESET_JITTER seconds is the same window; a real reset moves it by minutes or more.
    One exception: a call that starts an idle window (see _started_idle_window) pays what it used.
    read_at is the epoch time of the before-reading."""
    points = {}
    for name, old in before.items():
        new = (after or {}).get(name)
        if new is None or new["used"] < old["used"]:
            points[name] = 100.0
        elif abs(new["reset"] - old["reset"]) > RESET_JITTER and not _started_idle_window(name, old, new, read_at):
            points[name] = 100.0
        else:
            points[name] = round(new["used"] - old["used"], 8)
    return points


def record(call, **fields):
    _history.record("window_call", call=call, **fields)
    # A failed history write must not create an unaccounted launch.
    if not any(r.get("call") == call and r.get("ended") == fields.get("ended")
               for r in _history.read()):
        raise Refused("could not record the provider window reservation")


@contextmanager
def reserve(provider, budget, timeout, **snapshot_options):
    """Hold all remaining points until the call ends and its consumption is recorded.

    A provider gives no reliable maximum consumption per call. Serialize its calls, including
    calls from other dispatch processes in this checkout. A crash leaves the reservation in
    history until its deadline and rolling span pass.
    With the cap off, release the lock after recording the reservation. Overlapping calls can
    count the same provider usage more than once. A later cap counts every recorded delta.
    """
    if provider not in ("claude", "codex"):
        raise Refused(f"{provider} reports no verified usage window")
    if not getattr(_config, "RUNS", None):
        raise Refused("no configured history store for the provider window cap")
    dispatch = dispatch_args.get()
    if dispatch is not None:
        override = call_budget(dispatch)
        if override is not None:
            budget = min(budget, override) if budget is not None else override
    _config.RUNS.mkdir(parents=True, exist_ok=True)
    with open(_config.RUNS / f"budget-{provider}.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        st = cap_state(provider, budget)
        if not st["ok"]:
            raise (Refused if st.get("error") else CapExhausted)(cap_line(st), st["frees"])
        read_at = time.time()
        before = _runner.usage_windows(provider, timeout=timeout, **snapshot_options)
        verify(provider, before, st)
        call = uuid4().hex
        record(call, provider=provider, pid=os.getpid(), deadline=time.time() + timeout + 90, before=before,
               points={} if st["off"] else {name: w["left"] for name, w in st["windows"].items()})
        if st["off"]:
            fcntl.flock(lock, fcntl.LOCK_UN)
        try:
            yield
        finally:
            after = _runner.usage_windows(provider, timeout=timeout, **snapshot_options)
            record(call, provider=provider, ended=time.time(), before=before, after=after, points=consumption(before, after, read_at))
