"""Priority score for ordering work: no I/O. tasks maps id -> task dict."""
from . import tasks as _tasks

SIZE = {"easy": 1, "medium": 3, "hard": 8, "human": 3}
NEUTRAL_COD = 50
UNBLOCK_WEIGHT = 60  # medium w/ 2 dependents beats easy while cod < 60 (covers NEUTRAL_COD)
CLOSED = {"done", "dropped"}


def unblocks(t, tasks):
    """Open tasks that depend on t, directly or transitively. Cycle-safe.

    The walk stops at done or dropped tasks: a task past a closed link isn't
    waiting on t (deps_done needs every dependency done, so a dropped link
    blocks it for good, and a done link no longer waits on t).
    """
    tid = t.get("id")
    dependents = {}
    for i, o in tasks.items():
        for d in o.get("depends") or []:
            dependents.setdefault(d, []).append(i)
    seen, stack = set(), [tid]
    while stack:
        for i in dependents.get(stack.pop(), []):
            if i not in seen and i != tid and tasks[i].get("status") not in CLOSED:
                seen.add(i)
                stack.append(i)
    return len(seen)


def cod(t):
    try:
        v = float(t.get("cod"))
    except (TypeError, ValueError):
        return float(NEUTRAL_COD)
    if v != v:  # NaN
        return float(NEUTRAL_COD)
    return min(100.0, max(0.0, v))


def score(t, tasks):
    return (cod(t) + UNBLOCK_WEIGHT * unblocks(t, tasks)) / SIZE.get(t.get("tier"), max(SIZE.values()))


def _tier_rank(t):
    # Invariant: a missing or unknown tier sorts after every known tier and never raises.
    tiers = _tasks.TIERS
    return tiers.index(t.get("tier")) if t.get("tier") in tiers else len(tiers)


LAST = "last"  # `order: last` puts a task after every other one


def order_place(t):
    """(group, n): 0 and its place for a task a human placed (`order: <int>`, lowest first), 1 for
    a task with no place (the score decides), 2 for one set to last. Invariant: a value that is
    neither an integer nor `last` counts as no place and never raises."""
    v = str(t.get("order") or "").strip().lower()
    if v == LAST:
        return (2, 0)
    try:
        return (0, int(v))
    except ValueError:
        return (1, 0)


def sort_key(t, tasks):
    """Tasks with a place, then the score order, then tasks set to last (which go by score)."""
    return (order_place(t)[0], order_place(t)[1], -score(t, tasks), _tier_rank(t), _tasks.id_key(t.get("id")))
