"""The usage limit: parking a task the plan's limit stopped, and restarting it after the reset."""
from . import config as _config
from . import conflicts as _conflicts
from . import fix_rounds as _fix_rounds
from . import history as _history
from . import limits as _limits
from . import repro as _repro
from . import tasks as _tasks
from . import worker as _worker


# ---------- the usage limit ----------
# A worker or reviewer the plan's usage limit stops (limits.stop()) parks its task: `blocked`, with
# `limited: <reset, UTC ISO> <step>` in its frontmatter, a Notes line and a `limited` history row
# holding what a restart needs (session, tier, what a round was fixing, FOUND and EVIDENCE lines
# so far). No human task, no --escalate, no round used up; the worktree and branch stay. The run
# launches nothing more before the reset. A scan at or after it moves the task back to doing
# (the mark goes) and restarts that step: `worker` (its first worker, an answered one, an
# escalated one or an until-done round), `fix N` (review fix round), `verify N` (verify, weaken,
# prove, harden or evidence round), `conflict N` (its row keeps the round's conflict context, so
# the restarted run's merge gets conflict_checks() before the task goes on), or `review` (the gate
# runs again from the top, the worker doesn't). `approved:` is never touched, and only dispatch
# and a human's close write the mark.

LIMITED = "limited"

LIMIT_PROMPT = ("The usage limit stopped your work on {id} during {what} ({text}). It has reset now.\n"
                "Carry on from where you were on branch `{branch}` in {wt}: check `git status` and `git log`, then "
                "finish.\n{tail}")

LIMIT_LINES = ("An earlier run on this task was stopped by the usage limit during {what} ({text}); the limit has "
               "reset. Its commits are on this branch: carry on from where it was and finish the task.\n{round}")


MOVE_LINES = ("An earlier run on this task stopped during {what} on {frm} ({text}). Dispatch moved the task to "
              "this provider, so it goes on without a wait. Its commits are on this branch and its uncommitted "
              "changes in the worktree: carry on from where it was and finish the task.\n{round}")


def move_note(move, step):
    """The Notes line of a parked step that moves to another provider (T-861)."""
    what = limit_step_text(step)
    rest = ("the review runs again there" if move["review"] else
            "a fresh worker carries on there with the saved task context")
    return (f"moved {what} from {move['from']} to {move['to']}: {move['from']} is {move['why']}. The branch, "
            f"worktree, commits and round stay, and {rest}.")


def limit_step_text(step):
    """A `limited:` step in words: `fix 2` -> `review fix round 2`."""
    kind, _, n = str(step or "worker").partition(" ")
    return {"worker": "its run", "review": "the review", "fix": f"review fix round {n}",
            "verify": f"verify fix round {n}", "conflict": f"conflict round {n}"}.get(kind, str(step))


def limit_round_lines(lim):
    """Prompt lines for a fresh worker restarting a round the usage limit stopped: what the
    round was fixing, as that round's own fresh worker would have been told."""
    kind, fixing = lim.get("kind"), lim.get("fixing")
    if not fixing:
        return ""
    if kind == "conflict":
        return ("The round it stopped in: the branch conflicts with its base, which moved since the work "
                f"started.\n\n{fixing}\n")
    if kind == "review":
        return _repro.veto_lines(fixing)
    return {"weaken": _fix_rounds.weaken_lines, "prove": _fix_rounds.prove_lines, "harden": _fix_rounds.harden_lines,
            "evidence": _fix_rounds.evidence_lines}.get(kind, _fix_rounds.verify_lines)(fixing)


def limited_row(t):
    """The newest `limited` history row of task t (what its restart needs), or None."""
    return next((r for r in reversed(_history.read()) if r.get("event") == LIMITED and r.get("task") == t["id"]),
                None)


def park_limited(t, info, wt, branch, pubs, tier, at, escalated=None):
    """A worker or reviewer the usage limit stopped (info["limited"]): set t blocked with a
    `limited:` mark (reset `at`, epoch seconds, and the step), a Notes line and a `limited` history
    row. Worktree and branch stay; `approved:` is untouched. Caller holds the state lock."""
    lim, step, session = info.get("limited") or {}, info.get("step") or "worker", info.get("session")
    cur = _tasks.load(_config.ITEMS)[t["id"]]
    cur["status"], cur[LIMITED] = "blocked", f"{_limits.iso(at)} {step}"
    cur.pop("answered", None)
    _worker.add_note(cur, f"limited: the usage limit stopped {limit_step_text(step)} ({lim.get('text', '')}); dispatch "
                  f"resumes it at or after {_limits.clock(at)}, nothing to do. {_conflicts.kept_note(wt, branch, pubs)} "
                  f"(log {info.get('log')}" + (f", `claude --resume {session}` in {wt}" if session and info.get("cli") != "codex" else "") + ")")
    _tasks.dump(cur, _tasks.TASK_KEYS)
    _history.record(LIMITED, t, resets_at=int(at), step=step, session=session, log=info.get("log"), tier=tier,
                    text=lim.get("text"), kind=info.get("kind"), fixing=info.get("fixing"),
                    cli=lim.get("cli", "claude"), review_route=info.get("review_route"),
                    found=[[a, b, c] for a, b, c in info.get("found") or []],
                    evidence=[list(e) for e in info.get("evidence") or []],
                    decided=[list(d) for d in info.get("decided") or []], escalated=escalated,
                    # the fix loop's counts, so the restart goes on from them (T-527)
                    rnd=info.get("rnd"), vfixes=info.get("vfixes"), vetoes=info.get("vetoes"),
                    gate_fails=info.get("gate_fails"),
                    # a conflict round's context, so the restart's merge gets that round's checks (T-185)
                    **({"conflict": info["conflict"]} if info.get("conflict") and str(step).startswith("conflict ")
                       else {}))
