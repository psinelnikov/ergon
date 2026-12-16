"""The reviewer: its prompt, its agent and running it on a finished branch."""
import datetime
import json
import re
import time

from . import budget as _budget
from . import config as _config
from . import gitops as _gitops
from . import history as _history
from . import limits as _limits
from . import policies as _policies
from . import prompts as _prompts
from . import repro as _repro
from . import tasks as _tasks
from . import weakening as _weakening
from . import worker as _worker


def decided_text(decided):
    """The reviewer prompt's section on a worker's DECIDED lines, or '' for none."""
    if not decided:
        return ""
    return REVIEW_DECIDED.format(lines="".join(
        f"- DECIDED: {w}" + (f" — {y}" if y else "") + (f" — {e}" if e else "") + "\n" for w, y, e in decided))


REVIEW_PROMPT = """You are reviewing {id} before it lands.

Working tree: {wt}, on branch {branch}, cut from {base}. A {tier}-tier worker says the task is done.
{companions}{rules}
{evidence}
The task file:

{text}
{notes}
The diff, `git diff {base}...{branch}`{size}:

{diff}
{found}{waived}{others}
A `REVIEW: fail` comes with its proof on the lines before it: `REPRO: <one-line shell command>` that
exits non-zero on this branch's tip because of the defect, and `EXPECT: <what it shows when the task
is right>`; or `REPRO: none — <which out-of-bounds rule>` for a fail no run can prove. Dispatch reruns
the command in a fresh checkout of the tip; a fail it doesn't prove goes to a human, not a fix round.
"""
REVIEW_OTHERS = """
This branch had a conflict with its base, and a conflict round merged it. The other side's tasks,
which landed on the base meanwhile:

{tasks}
Fail the branch (`REVIEW: fail`) if the resolution drops a listed task's Done when.
"""
REVIEW_WAIVED = """
The worker waived the red-on-base proof (it said the change has no behaviour a test could check). Its reason:

{reason}

Check that this is true; if the change does have behaviour to test, fail the review.
"""
REVIEW_FOUND = """
The worker's FOUND lines, which dispatch files as follow-up tasks once this branch passes:

{lines}
A follow-up whose category is bugfix, refactor or chore, with declared touches, none under a \
[[protect]] rule, and a tier below human, goes straight to `ready` with no human reading it: it is \
approved by inheritance from this task. A missing category reads as feature, which waits for a \
human. Fail the branch (`REVIEW: fail`) if one of those non-feature follow-ups is really new \
behaviour a user would notice (a feature), or hides security-sensitive work (auth, signing, \
secrets, permissions, audit logging, safety settings) behind `bugfix`, and say which line and why.
The indented `<Label>: <text>` lines under an option are its optional fact fields (Size, Complexity, \
Uncertainty, Reuse, Example strength, \
Example weakness, Touches, Tier fit, Leaves behind, Undo cost, Upgrade path, Assumes, Checked, Precedent, \
You'll notice, Done when changes), filed with it for the human who chooses. Each is \
meant as a fact, not an opinion, and `Checked:` as a check the worker ran on that option's `Assumes:`; \
a follow-up feature isn't this branch's work, so don't fail the branch over them, but say so if one \
contradicts what you see in the code. A `single:` line under a feature is the worker's reason why no second \
variant meets the smallest-thing rule, so it is filed as one approach with no options; say so if the code \
shows a second variant that meets it.
"""
REVIEW_DECIDED = """
The worker's DECIDED lines, the choices it made on its own where the brief left them open \
(`DECIDED: <what> — <why> — <evidence>`):

{lines}
Fail the branch (`REVIEW: fail`) if a DECIDED line settles behaviour a user would notice that the \
brief left open (that was a `QUESTION:` for a human), and name the line.
"""
REVIEW_DIFF_MAX = 100_000  # characters inlined per diff; past that the reviewer runs git diff itself
REVIEW_LINE = re.compile(r"^\W*REVIEW:\s*(pass|fail)\b[\s—:–-]*(.*)$")


def reviewer_tier(tier):
    """Who reviews a tier's work: one tier above, capped at hard (hard reviews hard)."""
    return _config.WORKER_TIERS[min(_config.WORKER_TIERS.index(tier) + 1, len(_config.WORKER_TIERS) - 1)]


def review_agent():
    """The task-review definition (a project's .claude/agents/task-review.md wins over the
    plugin's), minus a model: run_review sets that from reviewer_tier()."""
    path = next(p for p in (_config.AGENTS / "task-review.md", _config.PLUGIN_AGENTS / "task-review.md") if p.exists())
    m = _tasks.parse(path)
    agent = {"description": m["description"], "prompt": m["_body"].strip()}
    tools = m.get("tools")
    if tools:
        agent["tools"] = tools if isinstance(tools, list) else [x.strip() for x in tools.split(",") if x.strip()]
    return agent


def review_diff(base, branch, repo=None):
    """(diff text for the prompt, size note). Past REVIEW_DIFF_MAX the prompt gets the stat only."""
    diff = _gitops.git("diff", f"{base}...{branch}", raw=True, cwd=repo)
    if len(diff) <= REVIEW_DIFF_MAX:
        return diff or "(empty)", ""
    stat = _gitops.git("diff", "--stat", f"{base}...{branch}", raw=True, cwd=repo)
    return stat, f" (too long to inline at {len(diff)} characters: its --stat follows; run it yourself)"


def tree_state(trees, branch, repos):
    """What a read-only reviewer must leave as it found it: each tree's HEAD and tracked changes,
    and where `branch` points in each repo."""
    return ([(_gitops.git("rev-parse", "HEAD", cwd=x), _gitops.dirty_paths(x)) for x in trees]
            + [_gitops.git("rev-parse", branch, cwd=r) for r in repos])


FINDERS = "(the finder's)"


def found_lines(found):
    """The REVIEW_FOUND section for a worker's FOUND lines (parse_found's), or '' for none."""
    if not found:
        return ""
    out = []
    for title, why, extra in found:
        touches = ", ".join(extra.get("touches") or []) or "none declared"
        out.append(f"- {title}" + (f" — {why}" if why else "")
                   + f"\n  category: {extra.get('category') or '(none: reads as feature)'}; "
                   + f"tier: {extra.get('tier') or FINDERS}; touches: {touches}\n"
                   + (f"  single: {extra['single']}\n" if extra.get("single") and not extra.get("lens") else "")
                   + (f"  crux: {extra['crux']}\n" if extra.get("crux") else "")
                   + (f"    {_tasks.SETTLED_LABEL}: {extra['settled_by']}\n" if extra.get("settled_by") else "")
                   + "".join(f"  option: {e['lens']}: {e['approach']} — optimizes for {e['optimizes']} — "
                             f"gives up {e['gives_up']} — regret if {e['regret']}\n"
                             + "".join(f"    {label}: {e[key]}\n" for key, label in _tasks.FACT_FIELDS if e.get(key))
                             for e in extra.get("lens") or [])
                   + "".join(f"  not filed: {x}\n" for x in extra.get("field_problems") or []))
    return REVIEW_FOUND.format(lines="".join(out))


def run_review(t, tier, base, wt, branch, pubs, args, agent, settings, rnd=None, found=(), evidence=None,
               waived=None, others="", decided=()):
    """Run the reviewer on a finished task branch and record its review event. Returns (failure
    reason or None, cost, reviewer tier, fixable). Only a last line of `REVIEW: pass` passes: no
    such line, a fail, output that isn't JSON, an error, a kill, a timeout, or a reviewer that
    changed the branch or worktree all block the landing. Only a `REVIEW: fail` is `fixable`
    (True), and only once its proof holds (check_repro: its REPRO exits non-zero on the branch tip,
    or it says `REPRO: none`): the rest leave the worker no findings to fix. A reviewer the usage limit stopped
    returns {"limited": limits.stop()'s dict} as `fixable`, one that couldn't reach the API
    {"offline": limits.unreachable()'s dict}: the task parks, to review again."""
    start = time.monotonic()
    log = _config.RUNS / (f"{t['id']}-{datetime.datetime.now():%Y%m%d-%H%M%S}-review"
                          + (str(rnd) if rnd and rnd > 1 else "") + ".json")
    failed, cost, who, fixable, spec = _run_review(t, tier, base, wt, branch, pubs, args, agent, settings, log,
                                                   found, evidence, waived, others, decided)
    seconds = round(time.monotonic() - start, 1)  # the reviewer's own time; the rerun's is the repro's
    repro = {}
    if failed and fixable is True:  # a fail that claims a defect: rerun its proof before a fix round
        row, failed, fixable = _repro.check_repro(t, branch, wt, pubs, spec, failed, rnd)
        repro = {"repro": row}
    _history.record("review", t, verdict="limited" if isinstance(fixable, dict) and "limited" in fixable
                    else "offline" if isinstance(fixable, dict) else "fail" if failed else "pass",
                    reviewer=who, tier=tier, reason=failed, cost=cost, seconds=seconds,
                    log=log, **repro, **_worker._round(rnd))
    if failed and fixable is True:
        _weakening.save_incident(t, "review", failed, base, branch, pubs, log=log, tier=tier)
    return failed, cost, who, fixable


def _run_review(t, tier, base, wt, branch, pubs, args, agent, settings, log, found=(), evidence=None,
                waived=None, others="", decided=()):
    who = reviewer_tier(tier)
    trees, repos = [wt] + [pub for _, pub in pubs], [None] + [c["path"] for c, _ in pubs]
    before = tree_state(trees, branch, repos)
    diff, size = review_diff(base, branch)
    companions = ""
    for c, pub in pubs:
        cdiff, csize = review_diff(c["trunk"], branch, c["path"])
        companions += (f"\nCompanion repo {c['name']}: worktree {pub}, branch {branch} cut from its "
                       f"{c['trunk']}. Its diff, `git -C {pub} diff {c['trunk']}...{branch}`{csize}:\n\n{cdiff}\n")
    rules = _worker.worker_rules()
    pol = _policies.policies_text()
    brief, notes = _worker.brief_and_notes(_tasks.difficulty_text(t["_path"].read_text()))
    prompt = REVIEW_PROMPT.format(id=t["id"], wt=wt, branch=branch, base=base, tier=tier, companions=companions,
                                  rules=(f"\nThe worker followed these project rules:\n\n{rules}\n" if rules else "")
                                  + (_prompts.REVIEW_POLICIES.format(policies=pol) if pol else ""),
                                  text=brief, notes=_worker.notes_block(notes), diff=diff, size=size, found=found_lines(found) + decided_text(decided),
                                  waived=REVIEW_WAIVED.format(reason=waived) if waived else "",
                                  others=REVIEW_OTHERS.format(tasks=others) if others else "",
                                  evidence=_worker.evidence_text(t["id"], *evidence) if evidence else "")
    cmd = ["claude", "-p", "--agents", json.dumps({"task-review": dict(agent, model=_config.LEGACY_TIERS[who])}),
           "--agent", "task-review", "--permission-mode", args.permission_mode, "--settings", settings,
           "--output-format", "json"]
    budget = _budget.call_budget(args)
    if budget:
        cmd += ["--max-budget-usd", str(budget)]
    out, err = _worker.run_proc(cmd + [prompt], wt, args.timeout * 60)
    log.write_text(out)
    if err.strip():
        log.with_suffix(".err").write_text(err)
    fail = lambda why, cost=0, fixable=False, spec=None: (
        f"review ({who}) failed: {why} (review log {log.relative_to(_config.HOME)})", cost, who, fixable, spec)
    if err.startswith(_worker.KILLED):
        return fail("killed by a second Ctrl-C")
    try:
        d = json.loads(out)
        if not isinstance(d, dict):
            raise ValueError
    except ValueError:
        return fail("reviewer output wasn't JSON" + (f" ({err.strip().splitlines()[0]})" if err.strip() else ""))
    cost = d.get("total_cost_usd") or 0
    try:
        changed = tree_state(trees, branch, repos) != before
    except _gitops.GitError:
        changed = True
    if changed:
        return fail("the reviewer changed the branch or worktree; it must stay read-only", cost)
    text = d.get("result") or ""
    lim = _limits.stop(d)
    if lim:
        return fail(f"stopped by the usage limit: {lim['text']}", cost, fixable={"limited": lim})
    if d.get("is_error"):
        # a call that never reached the API gave no verdict on the branch: an outage, not a failed review (T-558)
        why = fail(f"reviewer errored ({d.get('subtype') or d.get('terminal_reason')}): {text[:200]}", cost)
        return (why[0], cost, who, {"offline": {"text": why[0][:200]}}, None) if _limits.unreachable(d) else why
    last = next((l for l in reversed(text.strip().splitlines()) if l.strip()), "")
    m = REVIEW_LINE.match(last.strip(" *`"))
    if not m:
        return fail("reviewer didn't end with a `REVIEW: pass` or `REVIEW: fail` line", cost)
    if m[1] == "pass":
        return None, cost, who, False, None
    return fail(m[2].strip(" *`") or "(no reason given)", cost, fixable=True, spec=_repro.parse_repro(text))
