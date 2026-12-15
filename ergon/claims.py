"""Claims: how dispatchers in several clones share one queue (shared mode)."""
import datetime
import os
import re

from . import config as _config
from . import gitops as _gitops
from . import shared as _shared
from . import tasks as _tasks
from . import usage_limit as _usage_limit
from . import worker as _worker

print = _worker.print  # one write per line (T-717)


# ---------- claims (shared mode) ----------
# docs/shared-state.md, "Dispatch claims". With [shared], other clones dispatch from the same
# queue. Every scan syncs the state branch first (which is also how --watch sees a teammate's
# approval). Then each task is claimed before its worker launches: ready -> doing in a local commit
# that names this clone, pushed. A rejected push fetches and merges, and status merges as
# compare-and-set: if another dispatcher moved the task first, this clone's move is dropped and the
# task isn't launched. An epic's breakdown is claimed the same way, with a `breakdown:` field on
# the epic (claim_breakdown, below). done, blocked, asking and review are pushed as each task stops. Task
# branches stay in the clone that ran them, so a `review` hold's Note names it (`held: <user>@<host>`)
# and only that clone's `check` and `accept` look for the branch.

def say_sync(line):
    print(f"  sync     {line}", flush=True)


def sync_state():
    """Shared mode: sync the state branch for dispatch. Returns None, or why it failed (the
    commits stay local, and the next sync pushes them). Takes the state lock itself."""
    try:
        _shared.sync_core(say=say_sync, quiet=True)
    except SystemExit as err:
        return str(err)
    return None


def claim(tid, limited=None):
    """Shared mode, under the state lock, after the scan's sync: move tid ready -> doing (dropping
    `answered:`, as every launch does) in a commit naming this clone, and push it. With `limited`
    (its `limited:` mark as the scan saw it) the move is blocked -> doing, and the mark goes too.
    Returns None if this dispatcher holds the task now, else why not: then the task is as the
    remote has it, or back where it was if the claim couldn't be pushed."""
    cur = _tasks.load(_config.ITEMS).get(tid)
    if not cur or (cur["status"] != "ready" if not limited
                   else cur["status"] != "blocked" or cur.get(_usage_limit.LIMITED) != limited):
        return f"now {cur['status'] if cur else 'gone'} here, since the scan; not launched"
    held = offline_hold(cur)  # T-561, T-652: an outage or a dead dispatch holds it on this clone
    if held and held != _tasks.clone_id():
        return f"{held_text(cur, held)}; not launched"
    answered = cur.get("answered")
    _worker.put_status(tid, "doing", drop=("answered", _usage_limit.LIMITED))
    if held:  # the launch releases that hold, as it drops a limited: or answered: mark
        unhold(tid)
    # The body makes each claim its own commit: two clones claiming from the same tip in the same
    # second would otherwise make the very same commit, and both pushes would "succeed".
    _shared.commit_pending("dispatch", body=f"Claimed by {_tasks.clone_id()} in {_config.HOME} "
                                            f"({os.getpid()}-{os.urandom(4).hex()})")
    dropped = set()
    try:
        _shared.push_rounds(say_sync, dropped, quiet=True)
    except SystemExit as err:
        if tid not in dropped:
            unclaim(tid, answered, limited=limited, held=bool(held))
            return (f"couldn't push the claim, so it's back at {'blocked' if limited else 'ready'} and not "
                    f"launched: {err}")
    if tid in dropped:
        now = _tasks.load(_config.ITEMS).get(tid, {}).get("status")
        return f"another dispatcher claimed it first ({_shared.remote()} has it {now}); not launched"
    return None


def unclaim(tid, answered=None, push=False, limited=None, held=False):
    """Undo this clone's claim on tid: back to ready, with its `answered:` mark if it had one, or
    back to blocked with its `limited:` mark, in a commit; pushed if `push` (best effort). `held`:
    the claim released this clone's hold (offline_hold), which goes back on. Caller holds
    the state lock."""
    cur = _tasks.load(_config.ITEMS).get(tid)
    if not cur or cur["status"] != "doing":
        return
    cur["status"] = "blocked" if limited else "ready"
    if answered:
        cur["answered"] = answered
    if limited:
        cur[_usage_limit.LIMITED] = limited
    _tasks.dump(cur, _tasks.TASK_KEYS)
    if held:
        hold_parked(tid)
    _shared.commit_pending("dispatch")
    if push:
        try:
            _shared.push_rounds(say_sync, quiet=True)
        except SystemExit as err:
            say_sync(f"{tid} back at {cur['status']}, not pushed yet: {err}")


# ---------- parked tasks (T-526) ----------
# A task the usage limit parked (`limited:`) or whose worker asked (`asking:`, then `answered:`)
# resumes from what stays in the clone that ran it: its task branch and worktree, the worker's
# session transcript, and its `limited` / `question` history rows (runs/ is local). The marks sync
# to every clone, so in shared mode dispatch's Note names the clone that parked it, as a review
# hold's does (`held: <user>@<host>`, T-065), and every other clone's dispatch leaves it alone.
# Invariants:
# - the hold is the `(held: …)` at the end of the task's latest park Note (`dispatch: limited: …`
#   or `dispatch: asking: …`), added under the lock the park is written under, so it reaches other
#   clones in the same state commit as the mark. An older Note's `held:` (a review hold's) never
#   holds a later park, and a park Note without one (local mode, or before T-526) holds nothing:
#   any clone may resume that task, as before.
# - only a `limited:` or `answered:` task is held, so dropping its mark releases it to any clone,
#   which starts it afresh: a human's `ergon set T-N status=ready` for a limited one (T-379), and
#   for an answered one deleting the `answered:` line by hand and syncing (no command writes or
#   drops that mark but `answer`, a launch and `close`; the answer stays in the Notes).
# - T-561: an API outage parks its task at `ready` with no mark (dispatch.park_offline: its branch,
#   worktree, session and `offline` history row stay in that clone), so there the hold is the mark:
#   a ready task, with no `answered:`, whose latest park Note is an outage's (`dispatch: offline:
#   …`) is held by the clone that Note's `(held: …)` names (offline_hold). The holding clone's
#   claim strips that `(held: …)` in the commit that moves the task to doing (unclaim puts it back
#   if the launch is undone), as a launch drops a `limited:` or `answered:` mark, so a later return
#   to ready (a block a human readies, a reopen) holds nothing. A human releases it to any clone by
#   deleting the `(held: …)` by hand and syncing; that clone starts it afresh on a branch of its own.
# - T-652: a task whose dispatch died is put back to `ready` the same way (dispatch.recover_stranded:
#   its branch and worktree stay in that clone), so a `dispatch: stranded: … (held: <clone>)` Note
#   holds it exactly as an outage's does: same condition, same release by its claim or by hand.
# - clone_id() tells the clones apart (two checkouts of one user on one host share it), as it
#   must for review holds.

PARK_NOTE = re.compile(r"^- \d{4}-\d\d-\d\d dispatch: (limited|asking|offline|stranded): .*$", re.M)  # [1]: its kind
PARK_HELD = re.compile(r" \(held: ([^\s)]+)\)\s*$")  # the end of a park Note, as hold_parked writes it


def hold_parked(tid):
    """Shared mode, under the state lock, right after dispatch parked tid (usage_limit.park_limited,
    questions.park, dispatch.park_offline or dispatch.recover_stranded wrote its park Note), or as
    unclaim undoes a claim that released an outage's or a stranding's hold: end that Note with `(held: <this clone>)`, which parked_by reads back."""
    cur = _tasks.load(_config.ITEMS)[tid]
    body = cur["_body"]
    parks = list(PARK_NOTE.finditer(body))
    assert parks, f"{tid} has no park Note to name its clone in"  # the park was written under this lock
    end = parks[-1].end()
    cur["_body"] = body[:end].rstrip() + f" (held: {_tasks.clone_id()})" + body[end:]
    _tasks.dump(cur, _tasks.TASK_KEYS)


def release_text(tid, answered, ready_park=None):
    """How a human lets any clone start parked task tid afresh (see the invariants above)."""
    if ready_park:  # "offline" or "stranded": a ready task, with no mark to drop
        return (f"a human who deletes the `(held: …)` from the end of {tid}'s latest `dispatch: {ready_park}:` Note "
                "and syncs lets any clone start it afresh")
    if answered:
        return (f"a human's `ergon set {tid} status=ready` (then sync) lets any clone start it afresh "
                "(it drops `answered:`; the answer stays in its Notes)")
    return f"a human's `ergon set {tid} status=ready` lets any clone start it afresh"


def latest_park(t):
    """t's latest park Note (a PARK_NOTE match), or None."""
    parks = list(PARK_NOTE.finditer(t.get("_body") or ""))
    return parks[-1] if parks else None


def parked_by(t):
    """The clone t's latest park Note names (`held: …`), or None (see the invariants above)."""
    park = latest_park(t)
    m = PARK_HELD.search(park[0]) if park else None
    return m[1] if m else None


def offline_hold(t):
    """The clone holding ready task t because an API outage parked it there (T-561) or its dispatch
    died there (T-652): its latest park Note is `dispatch: offline|stranded: … (held: <clone>)`. Else
    None (see the invariants above)."""
    park = latest_park(t)
    if t.get("status") != "ready" or t.get("answered") or not park or park[1] not in ("offline", "stranded"):
        return None
    return parked_by(t)


def unhold(tid):
    """Strip the `(held: …)` from the end of tid's latest park Note: its claim releases an outage's or
    a stranding's hold (claim; hold_parked puts it back). Caller holds the state lock."""
    cur = _tasks.load(_config.ITEMS)[tid]
    park = latest_park(cur)
    body = cur["_body"]
    cur["_body"] = body[:park.start()] + PARK_HELD.sub("", park[0]) + body[park.end():]
    _tasks.dump(cur, _tasks.TASK_KEYS)


def parked_elsewhere(t):
    """In shared mode, the other clone that holds task t, parked there by the usage limit, an API
    outage or a dead dispatch, or answered after its worker asked there; None when any clone (or only this one) may
    resume it."""
    if not _config.SHARED:
        return None
    if _tasks.limited(t) or (t.get("status") == "ready" and t.get("answered")):
        who = parked_by(t)
    else:
        who = offline_hold(t)
    return who if who and who != _tasks.clone_id() else None


def held_text(t, who):
    """Why dispatch here leaves t alone: it is held on clone `who` (parked_elsewhere), and how a
    human releases it."""
    lim = _tasks.limited(t)
    kind = latest_park(t)[1] if not lim and offline_hold(t) is not None else None
    if kind:
        what, kept = (("an API outage stopped it there", "branch, worktree and session") if kind == "offline"
                      else ("its dispatch there died", "branch and worktree"))
        return (f"held on {who}: {what}, and its {kept} are in that clone, so only that clone's dispatch "
                f"carries it on; " + release_text(t["id"], False, ready_park=kind))
    where = (f"the usage limit stopped {_usage_limit.limit_step_text(lim[1])} there" if lim
             else "its worker asked there")
    return (f"held on {who}: {where}, and its branch, worktree and session are in that clone, so only that "
            f"clone's dispatch resumes it" + ("" if lim else " with the answer") + "; "
            + release_text(t["id"], not lim))


# A breakdown has no status to move, so its claim is a field on the epic: `breakdown: <user>@<host>
# until <UTC deadline> (<nonce>)`, written and pushed before the agent launches, the way claim()
# pushes a task's ready -> doing. The nonce makes each claim a different value, so when two clones
# claim from the same tip the merge sees both sides change the field and keeps the remote's
# (shared.merge_item): the clone whose push landed first holds it, and the other finds its value
# gone. The claim goes when the breakdown ends, however it ends (filed, blocked, crashed, killed),
# so a failed run doesn't hold the epic; this clone's `breakdown` history row still keeps its own
# dispatch from running it again, as in local mode. A dispatcher that dies outright leaves its
# claim behind, and that claim lapses at its deadline: the call's --timeout plus CLAIM_SLACK.
# `ergon breakdown E-NNN` by hand neither takes nor checks one.

BREAKDOWN_CLAIM = _shared.BREAKDOWN_CLAIM
CLAIM_SLACK = 15  # minutes a claim outlives its call's --timeout: filing and pushing after it
CLAIM_UNTIL = "%Y-%m-%dT%H:%M:%SZ"


def breakdown_claim(e, now=None):
    """The live breakdown claim on epic e (its `breakdown:` value), or None: no claim, one past
    its deadline, or one that doesn't say until when (so a garbled value never holds an epic)."""
    return live_claim(e, BREAKDOWN_CLAIM, now)


def live_claim(item, field, now=None):
    """The live claim in field `field` of a task or epic (see breakdown_claim), or None."""
    v = str((item or {}).get(field) or "").strip()
    m = re.search(r"\buntil (\S+)", v)
    if not m:
        return None
    try:
        until = datetime.datetime.strptime(m[1], CLAIM_UNTIL).replace(tzinfo=datetime.timezone.utc)
    except ValueError:
        return None
    return v if until > (now or datetime.datetime.now(datetime.timezone.utc)) else None


def claim_holder(v):
    """`dana@laptop until …` from a claim's value, without its nonce."""
    return re.sub(r"\s*\([0-9a-f]+\)$", "", v)


def claim_breakdown(eid, minutes):
    """Shared mode, under the state lock, after the scan's sync: write a breakdown claim on epic
    eid in a commit naming this clone, and push it. Returns (the claim's value, None) if this
    dispatcher holds it now, else (None, why not): then no claim of this clone's is left."""
    e = _tasks.load(_config.EPICS).get(eid)
    held = breakdown_claim(e)
    if held:
        return None, f"another dispatcher holds it ({claim_holder(held)}); not started"
    until = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=minutes + CLAIM_SLACK)
    mine = f"{_tasks.clone_id()} until {until:{CLAIM_UNTIL}} ({os.urandom(4).hex()})"
    e[BREAKDOWN_CLAIM] = mine
    _tasks.dump(e, _tasks.EPIC_KEYS)
    _shared.commit_pending("dispatch", body=f"Breakdown of {eid} claimed by {_tasks.clone_id()} in "
                                            f"{_config.HOME} ({os.getpid()})")
    try:
        _shared.push_rounds(say_sync, quiet=True)
    except SystemExit as err:
        release_breakdown(eid, mine)
        return None, f"couldn't push the claim, so it's dropped and the breakdown not started: {err}"
    cur = _tasks.load(_config.EPICS).get(eid)
    if not cur:
        return None, f"{eid} is gone since the sync; not started"
    now = cur.get(BREAKDOWN_CLAIM)
    if now != mine:
        return None, ("another dispatcher claimed it first (" + _shared.remote()
                      + (f" has it held by {claim_holder(now)}" if now else " had it claimed and released")
                      + "); not started")
    # what the claim's merge brought in: a teammate's breakdown that filed tasks, an edit to the brief
    why = (None if cur.get("status") == "open" else f"{eid} is {cur.get('status')}") \
        or _tasks.epic_problem(cur, _gitops.approvals()) \
        or (f"{eid} got tasks from another clone" if any(t.get("epic") == eid for t in
                                                          _tasks.load(_config.ITEMS).values()) else None)
    if why:
        release_breakdown(eid, mine, push=True)
        return None, f"{why}; claim released, not started"
    return mine, None


def release_breakdown(eid, mine, push=False):
    """Take this dispatcher's breakdown claim (value `mine`) off epic eid, in a commit; pushed if
    `push` (best effort). A claim that isn't `mine` any more is left alone. Caller holds the state
    lock."""
    e = _tasks.load(_config.EPICS).get(eid)
    if not e or e.get(BREAKDOWN_CLAIM) != mine:
        return
    e.pop(BREAKDOWN_CLAIM)
    _tasks.dump(e, _tasks.EPIC_KEYS)
    _shared.commit_pending("dispatch")
    if push:
        try:
            _shared.push_rounds(say_sync, quiet=True)
        except SystemExit as err:
            say_sync(f"breakdown claim on {eid} released, not pushed yet: {err}")


# A diagnosis (T-337) is claimed the same way (T-373): `diagnosing: <user>@<host> until <UTC deadline>
# (<nonce>)` on the blocked task, pushed before the opus call and taken off when it ends, however it
# ends. Task files merge every field three-way (shared.merge_item), so this one is compare-and-set as
# the breakdown claim is: two claims from one tip both change it, and the remote's stands. A claim the
# remote took and released since this clone's fetch counts too (T-628, shared.claims_cycled), though
# the remote's tip shows no claim, so the push races only a fetch, never a whole dispatch. While the
# claim is held, no other dispatcher (another clone, or another dispatch in this checkout) starts a
# diagnosis of the task. Once it ends, the `diagnosed` history row keeps this checkout from doing that
# block again; another clone's history has its own blocks. In local mode (T-377) the claim is the same
# field, written to the task file under the state lock and never committed or pushed: two dispatch
# processes in one checkout (only a standing dispatch refuses a second, T-374) check and take it under
# that one lock, so only one of them diagnoses a block. Invariant: only dispatch takes or checks it, in
# either mode; `ergon diagnose T-ID` by hand neither takes nor checks one.
# A base-red step (T-614) takes the same claim (T-622). Its rows are in this clone's history, so across
# clones the claim stops a dispatcher that sees it on the remote; once released it leaves nothing to
# tell another clone, whose history lacks the step's rows, that the step was taken.

DIAGNOSE_CLAIM = "diagnosing"


def diagnose_claim(t, now=None):
    """The live diagnosis claim on task t (its `diagnosing:` value), or None."""
    return live_claim(t, DIAGNOSE_CLAIM, now)


def claim_diagnosis(tid, row, minutes):
    """Under the state lock, after the scan (and in shared mode its sync): write a diagnosis claim on
    task tid (whose newest block is history row `row`; a base-red step's row also carries its stage as
    `_stage`, T-622). Shared mode commits it naming this clone and
    pushes it; local mode only writes the task file, which the other dispatch processes of this
    checkout read under the same lock (T-377). Returns (the claim's value, None) if this dispatcher
    holds it now, else (None, why not): then no claim of this clone's is left."""
    from . import diagnose as _diagnose  # here: diagnose imports this module
    t = _tasks.load(_config.ITEMS).get(tid)
    held = diagnose_claim(t)
    if held:
        return None, f"another dispatcher holds it ({claim_holder(held)}); not started"
    if not t:
        return None, f"{tid} is gone since the scan; not started"
    until = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=minutes + CLAIM_SLACK)
    mine = f"{_tasks.clone_id()} until {until:{CLAIM_UNTIL}} ({os.urandom(4).hex()})"
    t[DIAGNOSE_CLAIM] = mine
    _tasks.dump(t, _tasks.TASK_KEYS)
    if not _config.SHARED:  # T-377: the scan read t under this lock, so nothing else moved it since
        return mine, None
    _shared.commit_pending("dispatch", body=f"Diagnosis of {tid} claimed by {_tasks.clone_id()} in "
                                            f"{_config.HOME} ({os.getpid()})")
    try:
        _shared.push_rounds(say_sync, quiet=True)
    except SystemExit as err:
        release_diagnosis(tid, mine)
        return None, f"couldn't push the claim, so it's dropped and the diagnosis not started: {err}"
    cur = _tasks.load(_config.ITEMS).get(tid)
    if not cur:
        return None, f"{tid} is gone since the sync; not started"
    now = cur.get(DIAGNOSE_CLAIM)
    if now != mine:
        return None, ("another dispatcher claimed it first (" + _shared.remote()
                      + (f" has it held by {claim_holder(now)}" if now else " had it claimed and released")
                      + "); not started")
    # what the claim's merge brought in: a teammate's answer or retry that moved the task, a new block
    if row.get("_stage"):  # T-622: refusal() refuses a base-red block, so it's checked by its stage
        red = _diagnose.base_red_stage(cur, _tasks.load(_config.ITEMS))
        why = None if red and red[2] == row["_stage"] else f"{tid}'s base-red {row['_stage']} step is no longer due"
        now_row = red and red[0]
    else:
        why, now_row = _diagnose.refusal(cur, tid)
    if not why and not _diagnose.same_block(now_row, row):
        why = f"{tid} blocked again since the scan"
    if why:
        release_diagnosis(tid, mine, push=True)
        return None, f"{why}; claim released, not started"
    return mine, None


def release_diagnosis(tid, mine, push=False):
    """Take this dispatcher's diagnosis claim (value `mine`) off task tid, in a commit; pushed if
    `push` (best effort). A claim that isn't `mine` any more is left alone. Caller holds the state
    lock."""
    t = _tasks.load(_config.ITEMS).get(tid)
    if not t or t.get(DIAGNOSE_CLAIM) != mine:
        return
    t.pop(DIAGNOSE_CLAIM)
    _tasks.dump(t, _tasks.TASK_KEYS)
    if not _config.SHARED:  # T-377: a local claim is never committed
        return
    _shared.commit_pending("dispatch")
    if push:
        try:
            _shared.push_rounds(say_sync, quiet=True)
        except SystemExit as err:
            say_sync(f"diagnosis claim on {tid} released, not pushed yet: {err}")
