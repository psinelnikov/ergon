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
# What the provider calls made inside tag() are for (T-820): {"kind": str, "item": task or epic dict or None}
call_for = ContextVar("call_for", default=None)
SPANS = {"5h": 5 * 3600, "7d": 7 * 24 * 3600}
WINDOW_NAMES = {"5h": "the 5-hour limit", "7d": "the weekly limit"}


@contextmanager
def tag(kind, item=None):
    """Name the kind of each provider call made inside, and the task or epic it is for.

    A call for several tasks, such as a prep batch, passes no item. The usage reader never
    splits such a call by guess. The tag holds in this thread only, as dispatch_args does.
    """
    token = call_for.set({"kind": kind, "item": item})
    try:
        yield
    finally:
        call_for.reset(token)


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


def _bucket():
    return {"calls": 0, "shared": 0, **{name: {"points": 0.0, "measured": 0, "unmeasured": 0} for name in SPANS}}


def usage(rows=None):
    """Sum the window points of each finished provider call by the task or epic it was for (T-820).

    Returns {task or epic ID, or None: {provider: bucket, with "models": {model: bucket}}}. A bucket
    is {"calls", "shared", "5h", "7d"}, and each window is {"points", "measured", "unmeasured"}.
    Invariants, so a display can say what a number means:
    - A call for several tasks, and each row from before T-820, sums under None. It is never split.
    - An unmeasured window adds no points. Its 100 points hold the cap only, as measure() says.
    - A reading covers the whole plan, so other use of the plan during the call is in its points.
    - Overlapping calls of one provider count the same usage more than once. Each one counts in
      `shared`, whichever ends first. An unfinished call overlaps others until its deadline.
    - A provider's points are the sum over its models. Two providers' points never add up.
    - A 5-hour sum can pass 100, because a task can run across several 5-hour windows.
    """
    rows = _history.read() if rows is None else rows
    calls = {}
    for r in rows:
        if r.get("event") == "window_call" and r.get("call"):
            first = calls.setdefault(r["call"], dict(r, started=r.get("started") or _history.epoch(r.get("at"))))
            if "ended" in r:
                calls[r["call"]] = dict(r, started=first["started"])
    spans = {}
    for c in calls.values():
        end = c.get("ended") or c.get("deadline")
        if isinstance(c["started"], (int, float)) and isinstance(end, (int, float)):
            spans.setdefault(c.get("provider"), []).append((c["started"], end, c["call"]))
    shared = set()
    for each in spans.values():
        each.sort()
        for i, (_, end, call) in enumerate(each):
            for start, _, other in each[i + 1:]:
                if start >= end:
                    break
                shared.update((call, other))
    out = {}
    for c in calls.values():
        if "ended" not in c:
            continue
        unmeasured = c.get("unmeasured")
        if unmeasured is None:  # a row from before T-820
            try:
                unmeasured = measure(c["before"], c.get("after"), c["started"])[1]
            except (KeyError, TypeError, AttributeError):
                unmeasured = list(SPANS)
        provider = out.setdefault(c.get("task") or c.get("epic"), {}).setdefault(
            c.get("provider") or "unknown", dict(_bucket(), models={}))
        for b in (provider, provider["models"].setdefault(c.get("model") or "unknown", _bucket())):
            b["calls"] += 1
            b["shared"] += c["call"] in shared
            for name in SPANS:
                points = (c.get("points") or {}).get(name)
                if name in unmeasured or isinstance(points, bool) or not isinstance(points, (int, float)):
                    b[name]["unmeasured"] += 1
                else:
                    b[name]["points"] += points
                    b[name]["measured"] += 1
    return out


def _calls(n):
    return f"{n} call" + ("" if n == 1 else "s")


def _share(w, name=None):
    """One window of a bucket. Codex reports whole points, so a call can read 0: that is "<1%", not free."""
    if not w["measured"]:
        return f"{WINDOW_NAMES[name]} not measured" if name else "not measured"
    text = ("<1%" if w["points"] < 1 else f"{w['points']:.0f}%") + (f" of {WINDOW_NAMES[name]}" if name else "")
    return text + (f" ({_calls(w['unmeasured'])} not measured)" if w["unmeasured"] else "")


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


def measure(before, after, read_at=None):
    """(points, unmeasured). Missing data or a reset charges the worst case for that window.
    `unmeasured` names it: its 100 points hold the cap, they are not usage. A reset time that moved
    by up to RESET_JITTER seconds is the same window; a real reset moves it by minutes or more.
    One exception: a call that starts an idle window (see _started_idle_window) pays what it used.
    read_at is the epoch time of the before-reading."""
    points, unmeasured = {}, []
    for name, old in before.items():
        new = (after or {}).get(name)
        if (new is None or new["used"] < old["used"] or (abs(new["reset"] - old["reset"]) > RESET_JITTER
                                                         and not _started_idle_window(name, old, new, read_at))):
            points[name] = 100.0
            unmeasured.append(name)
        else:
            points[name] = round(new["used"] - old["used"], 8)
    return points, unmeasured


def consumption(before, after, read_at=None):
    """The points that measure() charges the cap."""
    return measure(before, after, read_at)[0]


# ---------- the chooser's view of a provider (T-859) ----------
# Invariants:
# - a call runs from its start row until its end row, while its process lives and before its deadline.
#   A call with no live process holds its points until cap_state() frees them: its provider is full.
# - a running call is left out of the one-point check. Under a percentage cap, it makes its
#   provider busy, not full, and reserve() waits for it.
# - a mean takes only measured windows of finished calls, so an unmeasured 100 never counts as usage.
READING_SECONDS = 600  # a recorded reading younger than this, with no window reset since, is reused
MEAN_CALLS = 10
WORKER_KINDS = ("worker", "fix", "resolve")  # one group; every other kind is the helper group


def group(kind):
    return "worker" if kind in WORKER_KINDS else "helper"


def _number(value):
    return type(value) in (int, float)


def _windows_ok(windows, now):
    return isinstance(windows, dict) and set(windows) == set(SPANS) and all(
        isinstance(w, dict) and _number(w.get("used")) and _number(w.get("reset")) and w["reset"] > now
        for w in windows.values())


def recorded_reading(provider, rows, now):
    """(time, windows) of the newest recorded reading of `provider` with no window reset since,
    or (None, None). It reads nothing new, so `dispatch --dry-run` makes no call (T-860)."""
    newest, windows = None, None
    for r in rows:
        if r.get("provider") != provider:
            continue
        if r.get("event") == "window_call":
            pairs = ((r.get("started"), r.get("before")), (r.get("ended"), r.get("after")))
        elif r.get("event") == "window_read":
            pairs = ((r.get("read_at"), r.get("windows")),)
        else:
            continue
        for at, seen in pairs:
            if _number(at) and (newest is None or at > newest) and _windows_ok(seen, now):
                newest, windows = at, seen
    return newest, windows


def reading(provider, rows, now, timeout=None):
    """The newest recorded windows of `provider`, when younger than READING_SECONDS and no window
    has reset since. Else a new reading, recorded as a window_read row. None when it reports none."""
    newest, windows = recorded_reading(provider, rows, now)
    if newest is not None and now - newest < READING_SECONDS:
        return windows
    windows = _runner.usage_windows(provider, timeout=timeout)
    if windows:
        _history.record("window_read", None, provider=provider, read_at=time.time(), windows=windows)
    return windows


def _alive(pid):
    """Whether process `pid` runs. A row without a pid counts as running."""
    if not isinstance(pid, int) or isinstance(pid, bool):
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def view(provider, rows, now):
    """(rows for cap_state, kinds of the running calls, means) of `provider`.
    means is {group: {window: mean points of its last MEAN_CALLS measured finished calls}}."""
    calls = {}
    for r in rows:
        if r.get("event") == "window_call" and r.get("provider") == provider and "call" in r:
            calls[r["call"]] = r
    kept, running, finished = [], [], []
    for r in calls.values():
        if "ended" in r:
            kept.append(r)
            if _number(r["ended"]) and isinstance(r.get("unmeasured"), list):
                finished.append(r)
        elif not _number(r.get("deadline")):
            continue
        elif _alive(r.get("pid")) and r["deadline"] > now:
            running.append(r.get("kind"))
        else:
            kept.append(r)
    finished.sort(key=lambda r: r["ended"], reverse=True)
    means = {}
    for name in ("worker", "helper"):
        mine = [r for r in finished if group(r.get("kind")) == name]
        means[name] = {}
        for window in SPANS:
            points = [p for r in mine if window not in r["unmeasured"]
                      and _number(p := (r.get("points") or {}).get(window))][:MEAN_CALLS]
            means[name][window] = sum(points) / len(points) if points else 0.0
    return kept, running, means


def room(provider, budget=None, rows=None, now=None, timeout=None, *, pending=(), recorded=False):
    """{"room", "busy", "running"} of `provider` for runner.choose(), or {"problem": why} when it
    cannot take a call. The room is the fewest points left across its windows, under the cap, less
    the mean points of each running call's group. `pending` lists the kinds of calls that a
    scheduler picked for `provider` and has not reserved yet: they count as running (T-860).
    With `recorded`, the room uses the last recorded reading of any age and adds its "read_at".
    With `recorded` and no such reading, "room" and "read_at" are None: unknown, not a problem."""
    now = time.time() if now is None else now
    rows = _history.read() if rows is None else rows
    kept, running, means = view(provider, rows, now)
    running += list(pending)
    st = cap_state(provider, with_dispatch(budget), kept, now)
    if not st["ok"]:
        return {"problem": cap_line(st)}
    read_at, windows = recorded_reading(provider, rows, now) if recorded else (None, reading(provider, rows, now, timeout))
    busy = not st["off"] and bool(running)
    if not windows:
        if recorded:
            return {"room": None, "busy": busy, "running": len(running), "read_at": None}
        return {"problem": f"{provider} reports no verified usage window"}
    left = {}
    for name, w in windows.items():
        if w["used"] > 99:
            return {"problem": f"{provider} has less than one point left in its {name} window"}
        left[name] = min(100 - w["used"], st["windows"][name]["left"])
        left[name] -= sum(means[group(kind)][name] for kind in running)
    state = {"room": min(left.values()), "busy": busy, "running": len(running)}
    return dict(state, read_at=read_at) if recorded else state


def with_dispatch(budget):
    """`budget` lowered by the dispatch's --budget or --budget-total, as reserve() applies it."""
    dispatch = dispatch_args.get()
    override = call_budget(dispatch) if dispatch is not None else None
    if override is None:
        return budget
    return min(budget, override) if budget is not None else override


def record(call, item=None, **fields):
    _history.record("window_call", item, call=call, **fields)
    # A failed history write must not create an unaccounted launch.
    if not any(r.get("call") == call and r.get("ended") == fields.get("ended")
               for r in _history.read()):
        raise Refused("could not record the provider window reservation")


def launched_model(provider, model):
    """The model a call's rows name. Callers pass the exact model that runner.pin() found, or the
    one the CLI reports (T-858). A launch that names no model and no CLI report reads as unknown."""
    return model or "unknown"


@contextmanager
def reserve(provider, budget, timeout, *, kind=None, model=None, **snapshot_options):
    """Hold all remaining points until the call ends and its consumption is recorded.

    A provider gives no reliable maximum consumption per call. Serialize its calls, including
    calls from other dispatch processes in this checkout. A crash leaves the reservation in
    history until its deadline and rolling span pass.
    With the cap off, release the lock after recording the reservation. Overlapping calls can
    count the same provider usage more than once. A later cap counts every recorded delta.

    Both rows name the call's task or epic and kind from tag(), else `kind`, and the model it
    launched with. Yields a dict: when the launch named no model, the caller sets its "model"
    to the one the CLI reports, before the block ends.
    """
    if provider not in ("claude", "codex"):
        raise Refused(f"{provider} reports no verified usage window")
    if not getattr(_config, "RUNS", None):
        raise Refused("no configured history store for the provider window cap")
    tagged = call_for.get() or {}
    item = tagged.get("item")
    budget = with_dispatch(budget)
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
        info = {"model": model}
        # `started` and `ended` bound the call, so usage() can find calls that overlap (T-789, T-820).
        fields = dict(provider=provider, kind=tagged.get("kind") or kind, started=read_at)
        record(call, item, **fields, model=launched_model(provider, model), pid=os.getpid(),
               deadline=time.time() + timeout + 90, before=before,
               points={} if st["off"] else {name: w["left"] for name, w in st["windows"].items()})
        if st["off"]:
            fcntl.flock(lock, fcntl.LOCK_UN)
        try:
            yield info
        finally:
            after = _runner.usage_windows(provider, timeout=timeout, **snapshot_options)
            points, unmeasured = measure(before, after, read_at)
            record(call, item, **fields, model=launched_model(provider, info["model"]), ended=time.time(),
                   before=before, after=after, points=points, unmeasured=unmeasured)
