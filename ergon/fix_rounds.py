"""The gates a finished branch must pass, and the fix rounds that send it back to its worker."""
import os
import re
import time

from . import config as _config
from . import gitops as _gitops
from . import harden as _harden
from . import history as _history
from . import nested as _nested
from . import prompts as _prompts
from . import prove as _prove
from . import repro as _repro
from . import review as _review
from . import runner as _runner
from . import tasks as _tasks
from . import weakening as _weakening
from . import worker as _worker


def done_checks(t, base, wt, branch, pubs):
    """A worker's done claim holds: no uncommitted changes in its worktrees, each gitlink it has a
    worktree of bumped to that worktree's tip (gitlink_problem), and a commit on the branch cites
    the task, or a report_only task committed nothing. None, or why not. Raises GitError."""
    for tree in [pub for _, pub in pubs]:
        if _gitops.dirty_paths(tree):
            return f"worker said done but left uncommitted changes in {tree}"
    for c, _ in pubs:  # before the parent's own status, which shows a missing bump as a change
        failed = _nested.gitlink_problem(t, base, branch, c) if c["gitlink"] else None
        if failed:
            return failed
    if _gitops.dirty_paths(wt):
        return f"worker said done but left uncommitted changes in {wt}"
    msgs = _gitops.git("log", "--format=%B%x1e", f"{base}..{branch}", raw=True)
    if not re.search(rf"\b{t['id']}\b", msgs) and not reported_without_commits(t, msgs, branch, pubs):
        return f"worker said done but no commit on {branch} cites {t['id']}"
    return None


def report_only(t):
    """Is t a check-and-report task, one whose work is its report and may commit nothing (its own
    `report_only: yes`, T-584)?"""
    return str(t.get("report_only", "")).strip().lower() in _tasks.YES


def reported_without_commits(t, msgs, branch, pubs):
    """done_checks' one exception to "a commit on the branch cites the task" (T-584): a
    report_only task whose branch has nothing committed at all, `msgs` (its `base..branch` log)
    empty and no commit on a companion's branch past that companion's trunk. Invariant: a branch
    that does carry commits still needs one citing the task, so everything that lands is traced
    to it; the empty branch lands as a no-op (merge_into). Uncommitted changes were refused
    before this runs. Raises GitError."""
    if msgs.strip() or not report_only(t):
        return False
    return not any(_gitops.git("rev-list", f"{c['trunk']}..{branch}", cwd=c["path"]) for c, _ in pubs)


def gate(t, tier, base, wt, branch, pubs, args, reviewer, settings, rnd=None, evidence=None, prove=True,
         found=(), waived=None, others="", decided=(), review_route=None, review_held=None):
    """After a worker says done, before the merge lock: its done claim holds, verify passes,
    then the reviewer passes if `review` names the task's tier or `tier`, the one that finished
    (after --escalate the lower tier's commits are on the branch too). The reviewer is one tier
    above `tier`. Touches only the task's own worktrees and branch, so a long verify or review
    doesn't hold the state lock. Returns (failure reason or None, review cost, fixable): a
    reviewer's `REVIEW: fail` is fixable (True), and so are a red verify ("verify"), a
    weakening veto ("weaken"), a test that passes on the base ("prove") and a failed harden
    proof ("harden"), each by a fix round (fix_loop). The weakening check runs first, on `t` as
    it was at launch; the red-on-base proof (unless `prove` is False: the worker waived it) and a
    harden task's proof run after its gates pass. A reviewer the usage limit stopped returns
    {"limited": …} and one that couldn't reach the API {"offline": …} as `fixable` (run_review's). The caller adds kept_note."""
    failed = done_checks(t, base, wt, branch, pubs)
    if failed:
        return failed, 0, False
    failed = _weakening.run_weakening(t, base, branch, pubs, rnd, tier)
    if failed:
        return failed, 0, "weaken"
    failed = _weakening.run_verify(t, wt, rnd)
    if failed:
        if "(runtime gate)" in failed:
            log = re.search(r"\(full output (\S+?)\)\s*$", failed)
            _weakening.save_incident(t, "runtime", failed, base, branch, pubs, log=log and log[1], tier=tier)
        return failed, 0, "verify"
    failed = _prove.run_prove(t, base, branch, rnd, tier) if prove else None
    if failed:
        return failed, 0, "prove"
    failed = _harden.run_harden(t, base, branch, rnd)
    if failed:
        return failed[0], 0, failed[1]
    if _tasks.needs_evidence(t, tier) and not (evidence and evidence[0]):
        refused = f" (refused: {'; '.join(evidence[1])})" if evidence and evidence[1] else ""
        return (f"worker said done but gave no EVIDENCE: file, and {t['id']} requires evidence{refused}", 0,
                "evidence")
    if review_route is None and t["tier"] not in _config.REVIEW and tier not in _config.REVIEW:
        return None, 0, False
    failed, cost, who, fixable = _review.run_review(t, tier, base, wt, branch, pubs, args,
                                            reviewer or _review.review_agent(), settings, rnd, found, evidence, waived, others, decided, route=review_route,
                                            held=review_held)
    print(f"  review   {t['id']}  {who}: " + ("pass" if not failed else "stopped by the usage limit"
                                                  if isinstance(fixable, dict) and "limited" in fixable
                                                  else "offline (couldn't reach the API)"
                                                  if isinstance(fixable, dict) else "fail")
          + (f" (round {rnd})" if rnd and rnd > 1 else ""), flush=True)
    return failed, cost, fixable


FIX_PROMPT = """The reviewer vetoed your work on {id} (fix round {n} of {rounds}): {veto}
{log}
Fix what it raised on {branch} in {wt}, and commit there citing {id}. The done checks, verify and
the review run again when you finish. End as before: a """+_prompts.FOUND_CLAUSE+""" line for each
piece of work you find but don't do, then `RESULT: done`, `RESULT: blocked — <why>`, or
`QUESTION:` lines and `RESULT: asking`.
"""


VERIFY_FIX_PROMPT = """Verify failed on your work on {id} (verify fix round {n} of {rounds}): {failed}

The last lines of its output:

{tail}

The full output is in {log}.
Fix it on {branch} in {wt}, and commit there citing {id}. The done checks and verify run again
when you finish. If the failure isn't caused by this branch (a flaky test, a broken trunk, a
missing tool), change nothing and end `RESULT: blocked — outside: <why>`: verify runs once more
as it is, and this doesn't use up a round. Otherwise end as before: a """+_prompts.FOUND_CLAUSE+"""
line for each piece of work you find but don't do, then `RESULT: done` or
`RESULT: blocked — <why>`.
"""


WEAKEN_FIX_PROMPT = """The weakening check vetoed your work on {id} (fix round {n} of {rounds}): {failed}

Your branch changes a gate file this task's touches: doesn't name, or adds a suppression marker
(which only a task whose suppress_ok: names the file may, or a harden task in a file its touches:
names). Revert the change to each file named above on {branch} in {wt}, fix the code instead, and
commit there citing {id}. If the rule itself is wrong, or a marker is really needed, revert it
anyway and end with a `FOUND: <title> — <why>` line naming the rule or the file and why: a human
approves a task whose touches: names the gate file, or whose suppress_ok: names the file for a
marker. Editing your task's touches: or suppress_ok: changes nothing: the check reads the task as
it was at launch, and only entries a human approved count on a later launch. The done checks and the gates run again when you finish. End as before: a
`FOUND: <title> — <why>` line for each piece of work you find but don't do, then `RESULT: done`
or `RESULT: blocked — <why>`.
"""


HARDEN_FIX_PROMPT = """The harden proof failed on your work on {id} (fix round {n} of {rounds}): {failed}

The full output of each replay is in {log}.
Fix it on {branch} in {wt}, and commit there citing {id}: make the check flag what it missed,
commit a minimal reproduction where an incident's patch can't be replayed, narrow a check that
flags code already on the base (don't rewrite that code here; say so on a FOUND line), and keep
each kept reproduction it names caught (the base's copy is what's replayed). The check
stays a check, never a sentence in a doc or a prompt. The done checks, the gates and the proof run
again when you finish. End as before: a `FOUND: <title> — <why>` line for each piece of work you
find but don't do, then `RESULT: done` or `RESULT: blocked — <why>`.
"""


PROVE_FIX_PROMPT = """The red-on-base proof failed on your work on {id} (fix round {n} of {rounds}): {failed}

Dispatch ran the runtime gate on the base with only this branch's test files overlaid, and it
didn't go red: your tests pass without your change, so they don't prove it. The full output is in
{log}.
Make at least one test fail on the base and pass on {branch}: test the behaviour this task adds or
fixes. Commit in {wt} citing {id}. The done checks, the gates and the proof run again when you
finish. If the change has no behaviour a test could pin (docs, a pure refactor), change nothing
and end `RESULT: blocked — outside: <why>`: the proof is waived, your reason goes in the task's
Notes, and the task goes on. Otherwise end as before: a `FOUND: <title> — <why>` line for each
piece of work you find but don't do, then `RESULT: done` or `RESULT: blocked — <why>`.
"""


EVIDENCE_FIX_PROMPT = """Your work on {id} is missing its evidence (fix round {n} of {rounds}): {failed}

This task requires proof that the work runs: test output, a screenshot, a recording. Produce it
inside {wt} (a regular file, no symlinks, at most {evmax} MB), and end with a line
`EVIDENCE: <path in the worktree> — <what it shows>` for each file, before the RESULT line. Commit
anything else there citing {id}. The done checks and the gates run again when you finish. End as
before: a `FOUND: <title> — <why>` line for each piece of work you find but don't do, then
`RESULT: done` or `RESULT: blocked — <why>`.
"""


# From pstack's attack-the-premise (T-384): once the worker attempts in one dispatch have failed
# the same gate twice, the next fix round is told to suspect what they all assumed, not the fixes.
PREMISE_AFTER = 2  # same-gate failures (the first attempt's counts) before a round gets PREMISE_SECTION

PREMISE_SECTION = """
This gate ({gate}) has now failed {count} times in this dispatch. Suspect the premise, not the
fixes: write down the one sentence every failed attempt assumed, then run something whose result
would differ if that sentence were false. Either fix from what that showed, or end
`RESULT: blocked — premise: <what it found>`.
"""


def gate_name(failed, fixable):
    """The gate a fix round answers, for counting same-gate failures: a verify layer named in
    run_verify's reason (`verify (runtime gate)`), the check's kind (weaken, prove, harden,
    evidence), or "review" for a reviewer's fail (fixable is then True, not a kind)."""
    if fixable == "verify":
        m = re.search(r"verify \((\w+) gate\)", failed or "")
        return m[1] if m else "verify"
    return fixable if isinstance(fixable, str) else "review"


def evidence_lines(failed):
    """Prompt lines for a fresh worker told its done lacked evidence."""
    return (f"The last attempt lacked its evidence: {failed}\nEnd with a line `EVIDENCE: <path in the worktree> — "
            "<what it shows>` for each artifact (test output, screenshot, recording) that proves the work runs; "
            "regular files inside the worktree only, no symlinks. The check runs again before this lands.\n")


def prove_lines(failed):
    """Prompt lines for a fresh worker told that its tests passed on the base."""
    _tail, log = verify_detail(failed)
    return (f"The red-on-base proof failed on the last attempt: {failed}\nThe full output is in {log}.\n"
            "Make at least one test fail on the base and pass on this branch: test the behaviour this task adds "
            "or fixes. The proof runs again before this lands. If the change has no behaviour a test could pin "
            "(docs, a pure refactor), change nothing and end `RESULT: blocked — outside: <why>`: the proof is "
            "waived and your reason goes in the task's Notes.\n")


def harden_lines(failed):
    """Prompt lines for a fresh worker told that the harden proof failed."""
    _tail, log = verify_detail(failed)
    return (f"The harden proof failed on the last attempt: {failed}\nThe full output of each replay is in {log}.\n"
            "Fix it on this branch: make the check flag what it missed, commit a minimal reproduction where an "
            "incident's patch can't be replayed, narrow a check that flags code already on the base, and keep "
            "each kept reproduction it names caught. The proof runs again before this lands.\n")


def weaken_lines(failed):
    """Prompt lines for a fresh worker told that the weakening check vetoed the branch."""
    return (f"The weakening check vetoed the last attempt: {failed}\n"
            "Revert the change to each file it names on this branch and fix the code instead; the check "
            "runs again before this lands. If the rule itself is wrong, revert it anyway and end with a "
            "`FOUND: <title> — <why>` line naming the rule and why: a human approves a task whose touches: "
            "names the file. Editing this task's touches: changes nothing.\n")


def verify_detail(failed):
    """(last ~200 lines of the verify output, its full log path) from run_verify's reason."""
    m = re.search(r"\(full output (\S+?)\)\s*$", failed)
    log = _config.HOME / m[1] if m else None
    try:
        tail = "\n".join(log.read_text(errors="replace").splitlines()[-200:])
    except (OSError, AttributeError):
        tail = "(output unavailable)"
    return tail, log or "(unknown)"


def verify_lines(failed):
    """Prompt lines for a fresh worker told that verify failed."""
    tail, log = verify_detail(failed)
    return (f"Verify failed on the last attempt: {failed}\nThe last lines of its output:\n\n{tail}\n\n"
            f"The full output is in {log}.\nFix it on this branch; verify runs again before this lands. "
            "If the failure isn't caused by this branch (a flaky test, a broken trunk, a missing tool), "
            "change nothing and end `RESULT: blocked — outside: <why>`.\n")


def _fresh_enough(at, held):
    """(True, None) while the last request is younger than review_resume_secs and its context is
    under review_resume_tokens, else (False, why). Both providers use it."""
    idle = max(0, time.time() - at)
    if idle >= _config.RESUME_SECS:
        return False, (f"its last request was {idle / 60:.0f} min ago, so its prompt cache has likely "
                       f"expired (review_resume_secs = {_config.RESUME_SECS})")
    if held >= _config.RESUME_TOKENS:
        return False, f"its context holds {held:,} tokens (review_resume_tokens = {_config.RESUME_TOKENS:,})"
    return True, None


def resume_choice(session, wt, *, task=None, route=None):
    """Resume the worker's own session for a fix round, or start a fresh one? Resumed only while
    its prompt cache is likely alive (its last request younger than review_resume_secs) and its
    context is light (under review_resume_tokens): resumed after that, the whole context is sent
    again uncached, and a fresh worker costs less. Anything unreadable goes fresh. Returns
    (True, None) or (False, why). From SClaude's review_keep (lib/review/review_round.sh)."""
    from . import transcripts
    if not session:
        return False, "the worker reported no session"
    if route and task:
        previous = next((row for row in reversed(_history.read()) if row.get("task") == task["id"]
                         and row.get("event") == "worker_end" and row.get("session") == session), None)
        if previous and previous.get("cli", "claude") != route.cli:
            return False, f"the worker provider changed from {previous.get('cli', 'claude')} to {route.cli}"
        if route.cli == "codex":
            context = _runner.codex_session(wt, session) if previous else None
            if not context:
                return False, "the Codex session evidence is missing"
            if context["configured_model"] != route.model:
                return False, "the Codex worker model setting changed"
            why = _runner.resume_effort_problem(route, previous, context)
            if why:
                return False, why
            got = _runner.codex_last_request(wt, session)
            if not got:
                return False, "its Codex rollout can't be read"
            return _fresh_enough(*got)
        why = _runner.resume_effort_problem(route, previous)
        if why:
            return False, why
        # T-860: a session never resumes on another model, as when the CLI no longer lists the old one
        was = (previous or {}).get("model")
        if (was and was != "unknown" and not _runner.is_family(was) and route.model
                and not _runner.is_family(route.model) and was != route.model):
            return False, f"the worker model changed from {was} to {route.model}"
    for cwd in dict.fromkeys([str(wt), os.path.realpath(wt)]):
        got = transcripts.last_request(session, cwd)
        if got:
            break
    else:
        return False, "its transcript can't be read"
    return _fresh_enough(*got)


def fix_round(t, tier, base, wt, branch, pubs, args, agents, settings, session, veto, rnd, verify=None, n=None,
              kind="verify", merged="", premise="", route=None):
    """Hand a reviewer's veto back to a worker on the same branch: its own session resumed if
    resume_choice() allows, else a fresh worker with the retry prompt. Returns run_worker's
    (verdict, reason, info), with info["resumed"] and, for a fresh one, info["fresh_because"].
    `verify` = (n, rounds) makes it a round for a red verify (`veto` is run_verify's reason), or
    with kind="weaken" for a weakening veto (run_weakening's), kind="prove" for tests that pass on
    the base (run_prove's) or kind="harden" for a failed harden proof (run_harden's). `rnd` numbers
    every worker run
    (logs, history); a review fix round's own count is `n`. `merged` (merged_text's) goes in the
    prompt after its first line: the failure is on dispatch's merge of a base that moved. `premise`
    (PREMISE_SECTION, filled) is added to the prompt, resumed or fresh, and marks the worker_end."""
    n, rounds = verify or (n, _config.REVIEW_ROUNDS)
    weaken = bool(verify) and kind == "weaken"
    harden = bool(verify) and kind == "harden"
    evid = bool(verify) and kind == "evidence"
    prove = bool(verify) and kind == "prove"
    what = ("evidence fix" if evid else "weaken fix" if weaken else "harden fix" if harden else "prove fix" if prove
            else "verify fix" if verify else "fix")
    lines = ((evidence_lines if evid else weaken_lines if weaken else harden_lines if harden else prove_lines if prove
              else verify_lines)(veto)) if verify else None
    after = kind if verify else "review"
    # The provider and exact model of the task's last worker at this tier (T-860).
    route = route or _worker.kept_route(t, tier, agents) or _worker.worker_route(tier, agents, t)
    resume, fresh_because = resume_choice(session, wt, task=t, route=route)
    tt = dict(t, tier=tier)
    if resume:
        _history.record("resumed", t, session=session, round=rnd, tier=tier)
        print(f"  {what:<8} {t['id']}  round {n}/{rounds}: resumed {session}", flush=True)
        if evid:
            prompt = EVIDENCE_FIX_PROMPT.format(id=t["id"], n=n, rounds=rounds, failed=veto, wt=wt,
                                                evmax=_worker.EVIDENCE_MAX // 1_000_000)
        elif weaken:
            prompt = WEAKEN_FIX_PROMPT.format(id=t["id"], n=n, rounds=rounds, failed=veto, branch=branch, wt=wt)
        elif prove:
            prompt = PROVE_FIX_PROMPT.format(id=t["id"], n=n, rounds=rounds, failed=veto, branch=branch, wt=wt,
                                             log=verify_detail(veto)[1])
        elif harden:
            prompt = HARDEN_FIX_PROMPT.format(id=t["id"], n=n, rounds=rounds, failed=veto, branch=branch, wt=wt,
                                              log=verify_detail(veto)[1])
        elif verify:
            tail, vlog = verify_detail(veto)
            prompt = VERIFY_FIX_PROMPT.format(id=t["id"], n=n, rounds=rounds, failed=veto, tail=tail,
                                              log=vlog, branch=branch, wt=wt)
        else:
            log = re.search(r"\(review log (\S+?\.json)\)", veto)
            prompt = FIX_PROMPT.format(id=t["id"], n=n, rounds=rounds, veto=veto, branch=branch, wt=wt,
                                       log=f"Its full review is in {_config.HOME / log[1]}.\n" if log else "")
        if merged:
            head, _, rest = prompt.partition("\n")
            prompt = f"{head}\n\n{merged.rstrip()}\n{rest}"
        verdict, why, info = _worker.run_worker(tt, base, wt, branch, pubs, args, agents, settings, rnd=rnd,
                                        prompt=prompt + premise, resume=session, after=after, premise=bool(premise),
                                        route=route)
    else:
        if route.effort is None:
            _history.record("dispatched", t, tier=tier, **_runner.route_fields(route), base=base,
                            branch=branch, worktree=wt, companions=[c["name"] for c, _ in pubs],
                            round=rnd, fresh_because=fresh_because)
        print(f"  {what:<8} {t['id']}  round {n}/{rounds}: fresh session ({fresh_because})", flush=True)
        lines = (merged + lines) if merged and lines else lines
        if premise:
            lines = (lines or _repro.veto_lines(veto)) + premise
        verdict, why, info = _worker.run_worker(tt, base, wt, branch, pubs, args, agents, settings, rnd=rnd,
                                        veto=veto, lines=lines, after=after, premise=bool(premise),
                                        fresh_because=fresh_because, route=route)
    info["fresh_because"] = info.get("fresh_because") or fresh_because
    info["resumed"] = resume and not info["fresh_because"]
    return verdict, why, info


UNTIL_DONE_TAIL = """If you need a decision, end with `QUESTION:` lines and `RESULT: asking`. Otherwise end as before:
`FOUND:` lines for work you find but don't do, then `RESULT: done` or `RESULT: blocked — <why>`.
"""

UNTIL_DONE_PROMPT = ("Your work on {id} stopped before it finished (until-done round {n} of {rounds}): {why}.\n"
                     "Carry on from where you were on branch `{branch}` in {wt}: check `git status` and "
                     "`git log`, then finish the task.\n" + UNTIL_DONE_TAIL)

UNTIL_DONE_LINES = ("The earlier run on this task stopped before it finished (until-done round {n} of {rounds}): "
                    "{why}.\nIts commits are on this branch: carry on from where it was and finish the task.\n"
                    + UNTIL_DONE_TAIL)

QUIT_PROMPT = ("Your work on {id} ended blocked. Your reason was: {why}.\n"
               "Unfinished work is not an obstacle. Check `git status` and `git log` on branch `{branch}` in {wt}.\n"
               "Keep the work that is already there, and finish the task on this branch.\n"
               "If you cannot proceed, name the exact command, file or rule that stops you.\n"
               + UNTIL_DONE_TAIL)


def until_done_note(stops, stop=""):
    """A block reason after until-done rounds: the last stop first, why no round followed it, then
    each earlier stop (rounds_note's shape)."""
    if len(stops) == 1:
        return stops[0] + stop
    return (f"{stops[-1]} (stop {len(stops)}, after {len(stops) - 1} until-done round(s)){stop}. Earlier stops: "
            + "; ".join(f"stop {i}: {v}" for i, v in enumerate(stops[:-1], 1)))


def rounds_note(last, vetoes, stop=""):
    """A block reason after fix rounds: the last failure first (review_retry quotes it and its
    log to the next worker), why no fix round followed it, then each earlier round's veto."""
    if not vetoes:
        return last + stop
    return (f"{last} (round {len(vetoes) + 1}, after {len(vetoes)} fix round(s)){stop}. Earlier rounds: "
            + "; ".join(f"round {i}: {v}" for i, v in enumerate(vetoes, 1)))
