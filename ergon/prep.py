"""`ergon prep`: run every stale prep step, in order, each one switchable off.

The steps are the functions T-326 made of the prep commands, plus restate (T-394): fill, grade,
tag, quiz, restate, mock, arch and diagram, in that order. Fill goes first because it edits briefs, which makes the later
steps' work stale. Each step's due() says what is stale by the step's own check; a step with nothing stale
makes no call. Each call gets the per-call budget; with a total cap, no new step starts once the
cap is spent, and each step's calls are capped at what is left of it.

`prep` in .ergon.toml lists the steps that run (default: all eight); leaving one out turns it off,
and an empty list turns prep off. Each run that runs a step writes one `prepped` history row
holding each step's cost.

Nothing here touches an approved brief's digest: fill writes only proposed briefs (and a missing
`category:`, outside the digest), grade and tag write fields outside it, and quiz, restate, mock,
arch and diagram write files under <state>/runs.
"""
import sys

from . import budget as _budget
from . import config as _config
from . import history as _history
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
    from . import grade as _grade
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
    """{step: [stale IDs], or None when .ergon.toml turns the step off}, in run order."""
    fns = functions()
    return {s: (list(fns[s][0]()) if s in _config.PREP else None) for s in STEPS}


def run(model=None, budget=None, cap=None, *, allowed=None, cap_settings=()):
    """Run each step that is on and has something stale, in order. Every call is capped at
    `budget`; once `cap` (USD, the whole run) is spent no new step starts, and a step's calls are
    capped at what is left. Returns {steps: {step: its run's info}, skipped: {step: why}, cost,
    warnings: [..]}. A step's failure is a warning; the next step still runs."""
    medium = _runner.resolve("medium", model=model)
    fns = functions()
    out = {"steps": {}, "skipped": {}, "cost": 0.0, "warnings": []}
    try:
        for s in STEPS:
            if s not in _config.PREP:
                out["skipped"][s] = "off"
                continue
            if not fns[s][0]():
                out["skipped"][s] = "nothing stale"
                continue
            route = _runner.resolve("easy", model=model) if s == "restate" else medium
            if allowed and not allowed(route):
                out["skipped"][s] = "waiting for the provider"
                continue
            left = None if cap is None else cap - out["cost"]
            if left is not None and left <= 0:
                out["skipped"][s] = f"the ${cap:.2f} cap is spent"
                continue
            call_budget = left if budget is None else budget if left is None else min(budget, left)
            print(f"ergon prep: {s}", flush=True)
            try:
                if route.cli == "codex":
                    names = cap_settings or (("--budget-total",) if cap is not None else ())
                    refusal = _runner.codex_budget_failure(call_budget, names)
                    if refusal:
                        raise SystemExit(f"ergon {s}: {refusal}")
                step_model = medium.model if medium.cli == route.cli == "claude" else route.model
                info = fns[s][1](step_model, call_budget)
            except SystemExit as err:  # a step's own refusal: a warning, the next step still runs
                info = {"ran": [], "wrote": {}, "cost": 0, "warning": str(err)}
            out["steps"][s] = info
            out["cost"] += info.get("cost") or 0
            if info.get("warning"):
                out["warnings"].append(info["warning"])
    finally:
        if out["steps"]:
            _history.record("prepped", None, model=medium.model, cost=round(out["cost"], 6),
                            steps={s: round(i.get("cost") or 0, 6) for s, i in out["steps"].items()})
    return out


def prep(args):
    """`ergon prep [--dry-run] [--budget USD] [--budget-total USD] [--model M]`."""
    if not _config.PREP:
        print("ergon prep: off (prep = [] in .ergon.toml)")
        return
    plan = due()
    width = max(len(s) for s in STEPS)
    if args.dry_run:
        if not any(plan.values()):
            print("ergon prep: nothing is stale; no call would be made")
        else:
            model = _runner.resolve("medium", model=args.model).model
            print(f"ergon prep --dry-run: would ask {model}, in this order:")
        for s, ids in plan.items():
            say = ("off (left out of prep in .ergon.toml)" if ids is None
                   else f"would run on {len(ids)}: {' '.join(ids)}" if ids else "nothing stale")
            print(f"  {s:<{width}}  {say}")
        return
    if not any(plan.values()):
        print("ergon prep: nothing is stale; no call made")
        return
    got = run(args.model, args.budget, args.budget_total, cap_settings=_budget.cap_settings(args))
    print("ergon prep:")
    for s in STEPS:
        if s in got["steps"]:
            info = got["steps"][s]
            wrote = " ".join(sorted(info.get("wrote") or {})) or "nothing"
            print(f"  {s:<{width}}  wrote {wrote}; ${info.get('cost') or 0:.2f}"
                  + ("  (warning)" if info.get("warning") else ""))
        else:
            why = got["skipped"].get(s, "")
            print(f"  {s:<{width}}  {'off (left out of prep in .ergon.toml)' if why == 'off' else why}")
    print(f"  total  ${got['cost']:.2f}")
    for w in got["warnings"]:
        print(f"warning: {w}", file=sys.stderr)
    if got["warnings"]:
        raise SystemExit(1)
