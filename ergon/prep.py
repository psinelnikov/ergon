"""`ergon prep`: run every stale prep step, in order, each one switchable off.

The steps are the functions T-326 made of the prep commands, plus restate (T-394): fill, grade,
tag, quiz, restate, mock, arch and diagram, in that order. Fill goes first because it edits briefs, which makes the later
steps' work stale. Each step's due() says what is stale by the step's own check; a step with nothing stale
makes no call. Each call uses the rolling cap for its provider.

`prep` in .ergon/config.toml lists the steps that run (default: all eight); leaving one out turns it off,
and an empty list turns prep off. Each run that runs a step writes one `prepped` history row
holding each step's cost.

Nothing here touches an approved brief's digest: fill writes only proposed briefs (and a missing
`category:`, outside the digest), grade and tag write fields outside it, and quiz, restate, mock,
arch and diagram write files under <state>/runs.
"""
import sys
import time

from . import budget as _budget
from . import config as _config
from . import grade as _grade
from . import history as _history
from . import limits as _limits
from . import runner as _runner
from . import worker as _worker

print = _worker.print  # one write per line (T-717)

STEPS = _config.PREP_STEPS


def functions():
    """{step: (due, run)}. Imported here: quiz lives in cli, which imports this module."""
    from . import cli as _cli
    from . import concepts as _concepts
    from . import diagram as _diagram
    from . import fill as _fill
    from . import mock as _mock
    return {"fill": (lambda: sorted(_fill.due()), _fill.run),
            "grade": (_grade.due, _grade.run),
            "tag": (_concepts.due, _concepts.run),
            "quiz": (_cli.quiz_due, _cli.quiz_run),
            # restate after fill (fill edits briefs, which makes a restatement stale); restate_due
            # is the proposed tasks with no restatement for their current brief hash
            "restate": (_cli.restate_due, _cli.restate_run),
            "mock": (_mock.due, _mock.run),
            "arch": (_concepts.arch_due, _concepts.arch_run),
            "diagram": (_diagram.due, _diagram.run)}


def due():
    """{step: [stale IDs], or None when .ergon/config.toml turns the step off}, in run order."""
    fns = functions()
    return {s: (list(fns[s][0]()) if s in _config.PREP else None) for s in STEPS}


def run(model=None, budget=None, cap=None, *, allowed=None):
    """Run each step that is on and has something stale, in order. `budget` and `cap` are
    percentage overrides of the rolling cap. Returns {steps: {step: its run's info, with its use},
    skipped: {step: why}, cost, use (limits.add() of the steps'), warnings: [..]}. A step's failure is a warning; the next step still runs. After a usage limit
    or an outage the later steps on that provider wait, and run on another listed provider if
    one can take them; after a kill no later step runs. Each step takes the tier of its own
    [helpers] line. `model` is an explicit --model or None. Each step gets one chosen route."""
    fns = functions()
    out = {"steps": {}, "skipped": {}, "cost": 0.0, "use": {}, "warnings": []}
    stopped, killed = set(), False  # providers a step found limited or offline; a second Ctrl-C
    routes = {}  # {step: the route it ran on}, for the prepped row
    try:
        for s in STEPS:
            if s not in _config.PREP:
                out["skipped"][s] = "off"
                continue
            if not fns[s][0]():
                out["skipped"][s] = "nothing stale"
                continue
            if killed or _runner.KILL_ALL.is_set():
                out["skipped"][s] = _runner.KILLED_WHY
                continue
            call_budget = min((v for v in (budget, cap) if v is not None), default=None)
            # T-873: the chooser picks once per step, and grade.chosen() holds it for the step's calls.
            # A provider that stopped an earlier step, or that `allowed` refuses, is held.
            held = {cli: "waiting for the provider" for cli in _config.PROVIDERS
                    if cli in stopped or (allowed and not allowed(_runner.provider_route(cli, _config.HELPERS[s])))}
            try:
                route = _runner.helper_choice(s, model=model, budget=call_budget, held=held)
            except _runner.NoProvider as err:
                if model:  # an unknown --model: prep() names each provider's reason
                    raise
                out["skipped"][s] = "waiting for the provider" if set(err.reasons) <= set(held) else str(err)
                continue
            if route.cli in stopped or (allowed and not allowed(route)):  # one provider: no chooser
                out["skipped"][s] = "waiting for the provider"
                continue
            state = _budget.cap_state(route.cli, call_budget)
            if not state["ok"]:
                out["skipped"][s] = _budget.cap_line(state)
                continue
            print(f"ergon prep: {s}", flush=True)
            routes[s] = route
            t0 = time.time()
            try:
                # a batch for several tasks: its calls name no task. Each call takes the step's route.
                with _budget.tag("prep"), _grade.chosen(s, route):
                    if s == "tag":
                        info = fns[s][1](model, call_budget, budget_total=cap)
                    else:
                        info = fns[s][1](model, call_budget)
            except SystemExit as err:  # a step's own refusal: a warning, the next step still runs
                info = {"ran": [], "wrote": {}, "cost": 0, "warning": str(err)}
            # one prep job at a time: its "prep" calls since t0 are this step's (budget.tag above)
            info["use"] = _limits.since(t0, kinds=("prep",))
            out["steps"][s] = info
            out["cost"] += info.get("cost") or 0
            out["use"] = _limits.add(out["use"], info["use"])
            if info.get("warning"):
                out["warnings"].append(info["warning"])
                if stop := _grade.stop_of(info["warning"]):
                    stopped.add(stop["cli"])
                    killed = stop["kind"] == "killed"
    finally:
        if out["steps"]:
            # T-873: two steps can run on different providers. Older rows have no providers field.
            ran = {s: _grade.row_fields(s, routes[s]) for s in out["steps"]}
            _history.record("prepped", None, models={s: f["model"] for s, f in ran.items()},
                            providers={s: f["provider"] for s, f in ran.items()},
                            cost=round(out["cost"], 6),
                            steps={s: round(i.get("cost") or 0, 6) for s, i in out["steps"].items()})
    return out


def prep(args):
    """`ergon prep [--dry-run] [--budget PCT] [--budget-total PCT] [--model M]`."""
    try:
        _command(args)
    except _runner.NoProvider as err:  # an unknown --model: one line that names each provider's reason
        raise SystemExit(f"ergon prep: {err}")


def _command(args):
    if not _config.PREP:
        print("ergon prep: off (prep = [] in .ergon/config.toml)")
        return
    plan = due()
    width = max(len(s) for s in STEPS)
    if args.dry_run:
        if not any(plan.values()):
            print("ergon prep: nothing is stale; no call would be made")
        else:
            print("ergon prep --dry-run: would ask, in this order:")
        for s, ids in plan.items():
            say = ("off (left out of prep in .ergon/config.toml)" if ids is None
                   else f"would run on {len(ids)}: {' '.join(ids)}  ({_runner.helper_route(s, model=args.model).model})"
                   if ids else "nothing stale")
            print(f"  {s:<{width}}  {say}")
        return
    if not any(plan.values()):
        print("ergon prep: nothing is stale; no call made")
        return
    got = run(args.model, args.budget, args.budget_total)
    print("ergon prep:")
    for s in STEPS:
        if s in got["steps"]:
            info = got["steps"][s]
            wrote = " ".join(sorted(info.get("wrote") or {})) or "nothing"
            print(f"  {s:<{width}}  wrote {wrote}; {_limits.text(info.get('use'))}"
                  + ("  (warning)" if info.get("warning") else ""))
        else:
            why = got["skipped"].get(s, "")
            print(f"  {s:<{width}}  {'off (left out of prep in .ergon/config.toml)' if why == 'off' else why}")
    print(f"  total  {_limits.text(got['use'])}")
    for w in got["warnings"]:
        print(f"warning: {w}", file=sys.stderr)
    if got["warnings"]:
        raise SystemExit(1)
