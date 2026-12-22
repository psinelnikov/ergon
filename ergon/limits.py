"""Claude usage window readings and provider limit recovery.

The runner reads the subscription windows before and after each call.
The probe uses a small internal dollar limit. It reports no window on an API key.
Historical window rows remain readable for reports that estimate past costs as window shares.
The shares section formats every display of what calls took from the limits.
"""
import os
import re
import time

from . import config as _config
from . import runner as _runner
from . import history as _history

PROBE_TIMEOUT = 90  # seconds
PROBE_BUDGET = 0.25  # USD: the probe's --max-budget-usd (it costs about $0.003), so no call goes uncapped
POOL = 10  # the last this many same-window measurements make the rate


def enabled():
    v = _config.CFG.get("limit_probe", True)
    if not isinstance(v, bool):
        raise _config.NotConfigured(f"{_config.CONFIG_FILE}: limit_probe is true or false")
    return v


def parse(out):
    return _runner.window(out)


def _probe_out(always=False, timeout=PROBE_TIMEOUT):
    """The probe call's stream-json output, or None: probes off (unless `always`), `claude` failed
    or timed out. Never raises."""
    try:
        if not always and not enabled():
            return None
        return _runner.probe("haiku", PROBE_BUDGET, timeout)
    except _config.NotConfigured:
        raise
    except Exception:  # noqa: BLE001 - a probe is a nicety, never a reason to stop
        return None


def probe(timeout=PROBE_TIMEOUT):
    """Read the 5-hour window with one minimal haiku call (about $0.003), or None: no
    subscription window, `claude` failed, a second Ctrl-C, or probes are off. Never raises."""
    out = _probe_out(timeout=timeout)
    return parse(out) if out is not None else None


def active(now=None):
    """Whether the plan's usage limit blocks a launch right now, per one probe call: {"limited":
    stop()'s dict} if the probe itself was stopped — its resets_at is the wait's, fresher than a
    parked task's mark — {"free": True} if a result came back at all, meaning this login isn't
    limited, or None when inconclusive (probes off, `claude` failed, no result line)."""
    out = _probe_out()
    res = _runner.result_line(out)
    if res is None:
        return None
    s = stop(res, now)
    return {"limited": s} if s else {"free": True}




def rate(rows=None, window="5h"):
    """(percentage points of the 5-hour window per USD, how many runs measured it), pooled over
    the last POOL same-window `window` rows; (None, 0) before any. window="7d": the same for the
    weekly window, from the rows that read it too."""
    rows = _history.read() if rows is None else rows
    b, a, same = ("week_before", "week_after", "week_same") if window == "7d" else ("before", "after", "same")
    got = [r for r in rows if r.get("event") == "window" and r.get(same)
           and isinstance(r.get(b), (int, float)) and isinstance(r.get(a), (int, float))
           and isinstance(r.get("cost"), (int, float)) and r["cost"] > 0][-POOL:]
    dollars = sum(r["cost"] for r in got)
    if not got or dollars <= 0:
        return None, 0
    points = sum(100 * (r[a] - r[b]) for r in got)
    return points / dollars, len(got)


def rates(rows=None):
    """{window: rate()'s points per USD, or None before any measurement}, for each window."""
    rows = _history.read() if rows is None else rows
    return {w: rate(rows, w)[0] for w in WINDOWS}


# ---------- shares of the provider limits (T-821) ----------
# Every display shows what calls took from each provider's limits in one format, `5h 11%, 7d 2%`,
# and never a dollar amount. A "use" is {provider: bucket}, the shape budget.usage() gives one ID:
# a bucket is {"calls", "shared", "5h", "7d", "models": {model: bucket}}, and each window is
# {"points", "measured", "unmeasured"}, plus "estimated": the rows priced from their dollar cost.
# Invariants, checked in tests:
# - Measured points come from T-820's window_call rows, read by budget.usage() only.
# - A row that records a cost and owns no window_call row is from before T-820. A Claude row with a
#   cost is estimated at rate() and marked ≈. Any other row is not measured.
# - A window that nothing measured or estimated prints "not measured", never 0%.
# - Two providers' points never add up: a use that covers several prints each one apart.
WINDOWS = ("5h", "7d")
# The window_call kinds (budget.tag) that end in each row that records a cost: history.SPEND_EVENTS.
OWNS = {"worker_end": ("worker", "fix", "reader", "resolve"), "review": ("review",), "breakdown": ("breakdown",),
        "diagnosed": ("diagnose",), "diagnose_failed": ("diagnose",), "prepped": ("prep",), "learned": ("learn",)}
NOT_MEASURED = "not measured"
ESTIMATE_NOTE = "≈: estimated from an older call's dollar cost"


def _bucket():
    return {"calls": 0, "shared": 0,
            **{w: {"points": 0.0, "measured": 0, "unmeasured": 0, "estimated": 0} for w in WINDOWS}}


def _add_bucket(into, b, factor=1):
    into["calls"] += b.get("calls", 0)
    into["shared"] += b.get("shared", 0)
    for w in WINDOWS:
        into[w]["points"] += b[w].get("points", 0) * factor
        for k in ("measured", "unmeasured", "estimated"):
            into[w][k] += b[w].get(k, 0)


def add(*uses, factor=1):
    """One use that sums several, each provider and model apart. `factor` scales the points,
    so add(use, factor=1 / n) is the mean of n runs."""
    out = {}
    for use in uses:
        for provider, b in (use or {}).items():
            into = out.setdefault(provider, dict(_bucket(), models={}))
            _add_bucket(into, b, factor)
            for model, m in (b.get("models") or {}).items():
                _add_bucket(into["models"].setdefault(model, _bucket()), m, factor)
    return out


def estimate(cost, provider="claude", model=None, per=None):
    """The use of one call that recorded only its dollar cost: a Claude cost at rates() `per`,
    marked as estimated. A row with no cost, any other provider, or a window with no rate yet
    is not measured."""
    from . import budget as _budget
    per = rates() if per is None else per
    b = _bucket()
    b["calls"] = 1
    priced = provider == "claude" and isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost > 0
    for w in WINDOWS:
        if priced and per.get(w) is not None:
            b[w].update(points=cost * per[w], estimated=1)
        else:
            b[w]["unmeasured"] = 1
    return add({provider: dict(b, models={_budget.launched_model(provider, model): b})})


def _owner(r, kind):
    return r.get("task") or r.get("epic"), kind


def split(rows):
    """(calls, older, owned) of history rows in file order. calls: T-820's window_call rows. older:
    the rows that record a cost (OWNS) and own no call. owned: {id(row): its finished calls}.
    A row owns the finished calls of its task or epic and its kinds since the last such row, as
    a call's last row is written before the row that reports it."""
    calls, older, owned, pending = [], [], {}, {}
    for r in rows:
        ev = r.get("event")
        if ev == "window_call":
            if r.get("kind"):  # a row from before T-820 names no kind and no task: it is not read
                calls.append(r)
                if "ended" in r:
                    pending.setdefault(_owner(r, r["kind"]), []).append(r)
        elif ev in OWNS:
            mine = [c for k in OWNS[ev] for c in pending.pop(_owner(r, k), [])]
            if mine:
                owned[id(r)] = mine
            else:
                older.append(r)
    return calls, older, owned


def _use(calls, older, per=None):
    from . import budget as _budget
    out = add(*_budget.usage(calls).values())
    if older:
        per = rates() if per is None else per
        out = add(out, *(estimate(r.get("cost"), r.get("cli") or "claude", r.get("model"), per) for r in older))
    return out


def use(rows, per=None):
    """The use of history rows: their window_call rows as budget.usage() sums them, plus an
    estimate of each older row. Pass `per` (rates()) when rows is not the whole history."""
    return _use(*split(rows)[:2], per)


def by(rows, key, per=None):
    """{group: use} of history rows. key(row) names a row's group, a list of groups, or None to
    leave it out. split() runs over all the rows first, so a call and its row never count twice."""
    calls, older, _ = split(rows)
    groups = {}
    for i, part in enumerate((calls, older)):
        for r in part:
            got = key(r)
            for g in (got if isinstance(got, (list, tuple, set)) else [] if got is None else [got]):
                groups.setdefault(g, ([], []))[i].append(r)
    per = rates() if per is None and any(o for _, o in groups.values()) else per
    return {g: _use(c, o, per) for g, (c, o) in groups.items()}


def row_use(r, owned, per=None):
    """The use of one row that records a cost: its own calls (split()'s owned), else its estimate."""
    from . import budget as _budget
    if id(r) in owned:
        return add(*_budget.usage(owned[id(r)]).values())
    return estimate(r.get("cost"), r.get("cli") or "claude", r.get("model"), per)


def since_calls(t0, kinds=None, item=None, pid=None, rows=None):
    """The IDs of the calls that this process, or `pid`, started at epoch t0 or later. Only a call's
    first row names its pid. `kinds` and `item`, a task or epic ID, narrow them: dispatch runs
    calls for several tasks in one process."""
    rows = _history.read() if rows is None else rows
    pid = os.getpid() if pid is None else pid
    return {r.get("call") for r in rows if r.get("event") == "window_call" and r.get("kind") and r.get("pid") == pid
            and isinstance(r.get("started"), (int, float)) and r["started"] >= t0
            and (kinds is None or r["kind"] in kinds) and (item is None or (r.get("task") or r.get("epic")) == item)}


def since(t0, kinds=None, item=None, pid=None, rows=None):
    """The use of since_calls(), as budget.usage() sums them."""
    from . import budget as _budget
    rows = _history.read() if rows is None else rows
    ids = since_calls(t0, kinds, item, pid, rows)
    return add(*_budget.usage([r for r in rows if r.get("event") == "window_call" and r.get("call") in ids]).values())


def _window(w):
    if not (w["measured"] or w["estimated"]):
        return NOT_MEASURED
    # Codex reports whole points, so a measured call can read 0: that is "<1%", not free (T-820).
    return ("≈" if w["estimated"] else "") + ("<1%" if w["points"] < 1 else f"{w['points']:.0f}%")


def pair(b):
    """`5h 11%, 7d 2%` for one bucket, `5h ≈11%, ...` where estimated, or "not measured"."""
    if not any(b[w]["measured"] or b[w]["estimated"] for w in WINDOWS):
        return NOT_MEASURED
    return ", ".join(f"{w} {_window(b[w])}" for w in WINDOWS)


def text(use):
    """The one-line form: `5h 11%, 7d 2%`; over several providers, one pair each:
    `claude 5h 11%, 7d 2%; codex 5h 3%, 7d 1%`; "not measured" for no call."""
    if not use:
        return NOT_MEASURED
    if len(use) == 1:
        return pair(next(iter(use.values())))
    return "; ".join(f"{p} {pair(b)}" for p, b in sorted(use.items()))


def items(use):
    """The split form as [(depth, text)]: one item per provider at depth 0, with one per model under it."""
    if not use:
        return [(0, NOT_MEASURED)]
    out = []
    for p, b in sorted(use.items()):
        out.append((0, f"{p} {pair(b)}" + (f" ({b['shared']} of {b['calls']} calls overlapped others, "
                                           "so their points are shared)" if b.get("shared") else "")))
        out += [(1, f"{m} {pair(mb)}") for m, mb in sorted((b.get("models") or {}).items())]
    return out


def lines(use, indent=""):
    """items() as text lines, a model's two spaces in from its provider's."""
    return [indent + "  " * depth + t for depth, t in items(use)]


# ---------- limit stops ----------
# When the plan's limit runs out mid-run, `claude -p --output-format json` still prints a result,
# in one of these shapes (the first one is what dispatch's own logs show today):
#   {"is_error": true, "subtype": "success", "terminal_reason": "api_error", "api_error_status": 429,
#    "result": "You've hit your 5-hour limit · resets 10pm (Europe/Lisbon)"}
#   the same with "You've hit your limit · resets 3pm (America/New_York)", "5-hour limit reached ∙
#   resets 6:30pm", or a weekly one, "You've hit your weekly limit · resets Nov 21, 3pm (…)"
#   {"is_error": false, "subtype": "success", "result": "Claude AI usage limit reached|1794935400"}
#   (older Claude Code: the reset as epoch seconds, and no error flag)
# The text alone decides, and only when it is the whole reply (one short line): a worker's long
# report that talks about limits is never one. stop() is the one place these patterns live.

RETRY_MINUTES = 30  # no reset in the message and none from probe(): try again this much later
_EPOCH = re.compile(r"^Claude AI usage limit reached\|(\d{9,11})\s*$")
_LIMIT = re.compile(r"(?i)^(?:you(?:'|’)ve hit|you have hit|you(?:'|’)ve reached|you have reached)\s+your\s+"
                    r"(?:[\w-]+\s+){0,3}limit\b|^(?:[\w-]+\s+){0,3}limit reached\b|^claude ai usage limit reached\b")
_RESETS = re.compile(r"(?i)\b(?:resets|try again at)\s+(?:at\s+)?(?:(?P<mon>[A-Z][a-z]{2,8})\.?\s+(?P<day>\d{1,2}),?\s+(?:at\s+)?)?"
                     r"(?P<h>\d{1,2})(?::(?P<m>\d\d))?\s*(?P<ap>am|pm)?\b(?:\s*\((?P<tz>[\w/+-]+)\))?")
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")


def stop(d, now=None):
    """Is a `claude -p --output-format json` result `d` (the parsed dict) a stop by the plan's
    usage limit? {"text": the message, "resets_at": epoch seconds, or None when the message gives
    no reset that can be read} if so, else None. An ordinary error, a 429 without a limit message
    and a reply that merely mentions a limit are not."""
    if not isinstance(d, dict):
        return None
    text = str(d.get("result") or "").strip()
    if not text or "\n" in text or len(text) > 200:
        return None
    m = _EPOCH.match(text)
    if m:
        return {"text": text, "resets_at": int(m[1])}
    if not _LIMIT.search(text):
        return None
    return {"text": text, "resets_at": reset_time(text, now)}


def reset_time(text, now=None):
    """The epoch seconds a limit message's `resets <when>` names, or None. A time alone is the
    next one at or after now (an hour's slack: the message may be read a little after it was
    written); a date without a year is this year's, or next year's if that one is long past. The
    zone in brackets counts when this Python knows it, else local time."""
    import datetime
    m = _RESETS.search(text or "")
    if not m:
        return None
    h, mi, ap = int(m["h"]), int(m["m"] or 0), (m["ap"] or "").lower()
    if ap:
        if not 1 <= h <= 12:
            return None
        h = h % 12 + (12 if ap == "pm" else 0)
    if h > 23 or mi > 59:
        return None
    tz = None
    if m["tz"]:
        try:
            from zoneinfo import ZoneInfo
            tz = ZoneInfo(m["tz"])
        except Exception:  # noqa: BLE001 - an unknown zone, or no tz database: local time
            tz = None
    now_dt = datetime.datetime.fromtimestamp(now if now is not None else time.time(), tz).astimezone(tz)
    if m["mon"]:
        mon = m["mon"][:3].lower()
        if mon not in _MONTHS:
            return None
        try:
            at = now_dt.replace(month=_MONTHS.index(mon) + 1, day=int(m["day"]), hour=h, minute=mi,
                                second=0, microsecond=0)
        except ValueError:
            return None
        if at < now_dt - datetime.timedelta(days=30):
            at = at.replace(year=at.year + 1)
        return int(at.timestamp())
    # Invariant: the answer is the earliest wall-clock h:mi on yesterday/today/tomorrow (in tz, or
    # local time when tz is None) that is >= now - 1h. Each candidate gets the UTC offset in force on
    # its own date (a naive datetime's .timestamp() is local; a tz-aware one uses tz).
    floor = now_dt.timestamp() - 3600
    best = None
    for off in (-1, 0, 1):
        day = now_dt.date() + datetime.timedelta(days=off)
        cand = datetime.datetime.combine(day, datetime.time(h, mi))
        if tz is not None:
            cand = cand.replace(tzinfo=tz)
        ts = cand.timestamp()
        if ts >= floor and (best is None or ts < best):
            best = ts
    return int(best)


CODEX_FULL = 95  # percent: a Codex window this full counts as the one that stopped the worker


def resets_at(lim, now=None):
    """When to try again after limit stop `lim` (stop()'s): the reset its message names, else the
    one probe() reads, else RETRY_MINUTES from now; a reset that isn't ahead counts as none (the
    task would go straight back into the limit). Epoch seconds."""
    now = time.time() if now is None else now
    if isinstance(lim.get("resets_at"), (int, float)) and lim["resets_at"] > now:
        return int(lim["resets_at"])
    if lim.get("cli") == "codex":
        # Invariant: only a window at or near 100 percent can be the one that stopped the worker.
        wins = _runner.usage_windows("codex") or {}
        full = [w["reset"] for w in wins.values() if w["used"] >= CODEX_FULL]
        at = max(full, default=None)
    else:
        at = (probe() or {}).get("resets_at")
    if isinstance(at, (int, float)) and at > now:
        return int(at)
    return int(now + RETRY_MINUTES * 60)


# ---------- API outages (T-552) ----------
# When `claude` can't reach the API at all (no network, DNS down), `claude -p` still prints a
# result, after its own retries (about 3 minutes). What the 2026-12-04 outage left in dispatch's logs:
#   {"is_error": true, "subtype": "success", "terminal_reason": "api_error", "api_error_status": null,
#    "api_error": "connection_failed", "total_cost_usd": 0,
#    "result": "API Error: Can't reach the API server — check your internet or DNS (ENOTFOUND)"}
# That is neither the plan's usage limit (stop(): the API answered, and says when to come back) nor
# the task's fault: the API never answered. unreachable() is the one place this shape lives.
# Invariant: a reply with an HTTP status (a 429, a 529 overload, a 500) reached the API, so it is
# never an outage, and an outage is never a stop().

OUTAGE_MAX = 30 * 60  # seconds: the longest wait between two outage probes (dispatch backs off up to it)
_NET = re.compile(r"API Error: (?:Can(?:'|’)t reach the API server|Connection error)"
                  r"|API Error:[^\n]{0,160}?\b(?:ENOTFOUND|EAI_AGAIN|ECONNREFUSED|ECONNRESET|ETIMEDOUT|ENETUNREACH"
                  r"|EHOSTUNREACH|ENETDOWN)\b")


def unreachable_text(text):
    """Does `text` (a call's result, or a failure reason quoting one) carry a can't-reach-the-API
    error? For a call dispatch sees only as text: a diagnosis, prep, learn, a breakdown, a reviewer."""
    return bool(_NET.search(str(text or "")))


def unreachable(d):
    """Is a `claude -p --output-format json` result `d` (the parsed dict) a call that never reached
    the API? {"text": the message} if so, else None. Only an error result with no HTTP status
    counts: Claude Code's `api_error: connection_failed`, or a one-line `API Error:` that names a
    connection failure."""
    if not isinstance(d, dict) or not d.get("is_error") or d.get("api_error_status") not in (None, ""):
        return None
    text = str(d.get("result") or "").strip()
    if d.get("api_error") == "connection_failed" or ("\n" not in text and len(text) <= 300 and unreachable_text(text)):
        return {"text": text[:200] or "connection_failed"}
    return None


def reachable():
    """Does `claude` reach the API now, per one minimal haiku call (about $0.003, and nothing
    while it can't)? True if the API answered at all (a usage-limit stop is an answer), False if
    the call never reached it (unreachable()), None when inconclusive (`claude` failed, timed out
    or printed no result). Runs even with `limit_probe = false`: it is what ends dispatch's pause
    in an outage. Never raises."""
    res = _runner.result_line(_probe_out(always=True))
    if res is None:
        return None
    return not unreachable(res)


ISO = "%Y-%m-%dT%H:%M:%SZ"


def iso(epoch):
    """Epoch seconds as the UTC ISO time a `limited:` mark holds."""
    import datetime
    return datetime.datetime.fromtimestamp(int(epoch), datetime.timezone.utc).strftime(ISO)


def clock(epoch, now=None):
    """Epoch seconds as local `HH:MM`, with the date in front when it isn't today."""
    import datetime
    at = datetime.datetime.fromtimestamp(int(epoch))
    today = datetime.datetime.fromtimestamp(now if now is not None else time.time()).date()
    return at.strftime("%H:%M") if at.date() == today else at.strftime("%Y-%m-%d %H:%M")
