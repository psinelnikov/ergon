"""budget_cap: dispatch's spend cap across runs (T-329)."""
import time

from . import config as _config
from . import history as _history
from . import limits as _limits


# ---------- budget_cap: dispatch's spend cap across runs (T-329) ----------
# budget_cap in .ergon.toml caps what dispatch's claude -p calls spend over a rolling span, read
# back from the history's cost rows (history.spend), so a dispatch restarted after a crash or a
# reboot starts from what was already spent, not from zero. A USD cap counts the last 24 hours. A %
# cap is in the plan's units: points of the 5-hour window over the last 5 hours ("20%"), or of the
# weekly one over the last 7 days ("20%/7d"); a call's share is its cost times limits.rate() for that
# window, the pooled approximation T-055 reports (an upper bound: the window counts any other use
# of the plan too). The per-call cap stays USD: claude takes USD, and a share is only known after.
WINDOW_NAMES = {"5h": "the 5-hour window", "7d": "the weekly window"}
SPAN_NAMES = {"24h": "24 hours", "5h": "5 hours", "7d": "7 days"}


def cap_state(need=0, rows=None, now=None):
    """budget_cap as it stands now, or None when it isn't set: {"cap": config.budget_cap()'s dict,
    "span": seconds counted, "calls": [(epoch, USD)] in that span, "spent": USD, "rate": points per
    USD of the cap's window (the 5-hour one for a USD cap, shown only) or None before any
    measurement, "usd": the cap in USD (None: a % cap with no rate yet), "left": USD left (None
    likewise), "need": USD a launch must find left (one call's --budget; 0 with none), "ok": a launch
    or job may start, "frees": epoch seconds when one may again as old spend leaves the span (None:
    it may now, or ageing alone never frees enough)}. Invariant: ok only when what's left covers
    `need`, so with a per-call budget no launch starts that one call could take past the cap."""
    c = _config.BUDGET_CAP
    if not c:
        return None
    rows = _history.read() if rows is None else rows
    now = time.time() if now is None else now
    span = _config.CAP_SPANS[c["window"]]
    calls = _history.spend(rows, since=now - span)
    spent = sum(x for _, x in calls)
    rate = _limits.rate(rows, window="7d" if c["window"] == "7d" else "5h")[0]
    if rate is not None and rate <= 0:
        rate = None  # a window that never moved gives no conversion
    usd = c["amount"] if c["unit"] == "usd" else c["amount"] / rate if rate else None
    fits = lambda s: usd is not None and usd - s > 0 and usd - s >= need
    frees, rest = None, spent
    if usd is not None and not fits(spent):
        for at, x in calls:  # oldest first: when enough of it has left the span
            rest -= x
            if fits(rest):
                frees = at + span
                break
    return {"cap": c, "span": span, "calls": calls, "spent": spent, "rate": rate, "usd": usd,
            "left": None if usd is None else usd - spent, "need": need, "ok": fits(spent), "frees": frees}


def cap_money(st, usd):
    """`$1.20 (≈ 5.8%)`: USD, and its share of the cap's window when there is a rate."""
    return f"${usd:.2f}" + (f" (≈ {usd * st['rate']:.1f}%)" if st["rate"] else "")


def cap_amount(st):
    """budget_cap's amount in both units, as far as a measured rate allows."""
    c, rate, win = st["cap"], st["rate"], WINDOW_NAMES.get(st["cap"]["window"], "the 5-hour window")
    if c["unit"] == "usd":
        return f"${c['amount']:.2f}" + (f" (≈ {c['amount'] * rate:.1f}% of {win} at {rate:.1f}% per $)" if rate
                                        else " (no % figure: no measured rate of the 5-hour window yet)")
    return f"{c['amount']:g}% of {win}" + (f" (≈ ${st['usd']:.2f} at {rate:.1f}% per $)" if rate
                                           else " (no measured rate of it yet, so no USD figure)")


def cap_line(st):
    """One line: budget_cap's period, its amount in both units, what was spent and what's left."""
    out = (f"budget_cap {cap_amount(st)}, counted over the last {SPAN_NAMES[st['cap']['window']]} (rolling, "
           f"from the history): spent {cap_money(st, st['spent'])}")
    if st["left"] is not None:
        out += f", left {cap_money(st, max(st['left'], 0))}"
    if not st["ok"] and st["usd"] is not None:
        out += (f"; nothing launches until about {_limits.clock(st['frees'])}, as old spend leaves the span"
                if st["frees"] else "; nothing launches: " + (f"one call's --budget ${st['need']:g} is above it"
                                                              if st["need"] > st["usd"] else "it is spent"))
    return out


def cap_refusal(st, before, probing):
    """Why a run can't honour budget_cap `st` (cap_state()'s), or None. A % cap needs the plan's
    window: on an API key there is none, so it is refused rather than left silently uncapped."""
    c = st["cap"]
    win = WINDOW_NAMES.get(c["window"])
    if c["unit"] == "pct":
        what = f'budget_cap = "{c["text"]}" is a share of {win} of your plan'
        if not probing:
            return f"{what}, but limit_probe = false turns off the reading that measures it: turn it on, " \
                   f"or set budget_cap to USD (a number, like 20)"
        if before is None or (c["window"] == "7d" and not before.get("seven_day")):
            return (f"{what}, but this login reports no such window (an API key has none, so a % cap means "
                    f"nothing there). dispatch refuses rather than run uncapped: set budget_cap to USD "
                    f"(a number, like 20)")
        if st["usd"] is None:
            return (f"{what}, and no run has measured what a dollar is in it yet. Run dispatch once with a USD "
                    f"budget_cap (or none): each run reads the window before and after and records the rate")
    if st["usd"] is not None and st["need"] > st["usd"]:
        return f"one call's --budget ${st['need']:g} is above budget_cap's ${st['usd']:.2f}: nothing could launch"
    return None


def call_budget(args):
    """The --max-budget-usd a claude -p call gets, or None: --budget (under --watch, budget_call when
    --budget isn't given), capped at what's left of the run's caps when dispatch has set args.left.
    --watch always has a cap, so there every call gets one (T-329). Never below a cent: a call the
    caps' checks let start still passes a figure."""
    b = getattr(args, "budget", None) or None
    left = getattr(args, "left", None)
    left = left() if callable(left) else None
    if isinstance(left, (int, float)) and not isinstance(left, bool):  # dispatch's left_usd(): USD, or None
        left = max(int(left * 100) / 100, 0.01)
        b = left if b is None or left < b else b
    return b
