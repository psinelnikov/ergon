"""A worker's questions: parking a task until a human answers, and resuming it."""
import re

from . import config as _config
from . import conflicts as _conflicts
from . import history as _history
from . import prompts as _prompts
from . import shared as _shared
from . import tasks as _tasks
from . import worker as _worker


# ---------- questions ----------
# A worker that needs a decision ends with `QUESTION: <text>` lines (each optionally followed by
# `OPTIONS: a | b | c`) and `RESULT: asking`. Dispatch parks the task: status
# blocked, frontmatter `asking: <session>`, the questions as `question:` bullets in Notes, the
# worktree and branch kept. Only a human's `ergon answer` moves it on: it writes the answer to
# Notes, swaps `asking:` for `answered: <session>` and sets the task ready. The next dispatch
# clears `answered:` at launch and resumes that session with the answer (a fresh worker with the
# questions and answer in its prompt when resume_choice() says the cache is gone). A question
# asked in a conflict round keeps that round's context on its `question` row (conflict_context()),
# so the answered run's merge gets the round's checks (conflict_checks()) before the task goes on.

ASKING_MARK = "dispatch: asking:"
ACCEPT_CONFLICT_MARK = "the next dispatch resolves it, and it returns to review for your accept"
ACCEPT_REMERGE_MARK = ("the next dispatch runs the gates on its merge again (a fix round if red), and it returns to "
                       "review for your accept")
NO_SESSION = "-"


def parse_questions(text):
    """[(question, [options])] from a worker's QUESTION: / OPTIONS: lines. An OPTIONS line belongs
    to the QUESTION line directly before it, never to a FOUND line's."""
    out, last = [], None
    for l in text.splitlines():
        m = re.match(r"^\W*(QUESTION|OPTIONS|FOUND):\s*(.*?)\s*$", l)
        if not m:
            continue
        val = m[2].strip(" *`")
        if m[1] == "QUESTION":
            last = None
            if val:
                out.append((val, []))
                last = out[-1]
        elif m[1] == "FOUND":
            last = None
        elif last is not None and not last[1]:
            last[1].extend(o.strip(" *`") for o in re.split(r"\s+\|\s+", val) if o.strip(" *`"))
            last[1][:] = sort_options(last[1])
    return out


def option_lens(o):
    """The lens an option `<lens>: <approach> — gives up <cost>` opens with (lower case), or None."""
    m = re.match(r"^\s*([A-Za-z][\w-]*)\s*:", o)
    return m[1].lower() if m and m[1].lower() in _tasks.LENSES else None


def sort_options(opts):
    """opts in lens order (minimal, durable, operator, risk, defer); an option with no known lens
    keeps its place after the lensed ones. No option is marked or ranked above another."""
    return sorted(opts, key=lambda o: _tasks.LENSES.index(option_lens(o)) if option_lens(o) else len(_tasks.LENSES))


def note_line(text):
    return re.sub(r"\s+", " ", text).strip()


def question_note(q, opts):
    return note_line(q) + (f" [options: {' | '.join(note_line(o) for o in opts)}]" if opts else "")


def asked(t):
    """(questions [(text, [options])], the human's answer or None) of t's last question round,
    read back from its Notes."""
    notes = _shared.split_notes(t.get("_body") or "")[1]
    bullets = [l[2:].strip() for l in notes if l.startswith("- ")]
    start = max((i for i, b in enumerate(bullets) if ASKING_MARK in b), default=None)
    if start is None:
        return [], None
    qs, ans = [], None
    for b in bullets[start + 1:]:
        m = re.match(r"^\S+ question: (.*?)(?: \[options: (.*)\])?$", b)
        if m:
            qs.append((m[1], sort_options([o.strip() for o in (m[2] or "").split(" | ") if o.strip()])))
        m = re.match(r"^\S+ answer by .*?: (.*)$", b)
        if m:
            ans = m[1]
    return qs, ans


def qa_text(t):
    """The question round and its answer, as prompt lines."""
    qs, ans = asked(t)
    lines = [f"Q{i}: {q}" + (f" (options: {' | '.join(o)})" if o else "") for i, (q, o) in enumerate(qs, 1)]
    return "\n".join(lines + [f"Answer: {ans or '(none recorded)'}"])


ANSWER_NOTE = ("It steers the work only: it doesn't change the task's tier, touches:, accept: or approval. "
               "If following it would need one of those, change nothing and end "
               "`RESULT: blocked — re-plan: <why>`.")

ANSWER_PROMPT = """A human answered the question(s) you asked on {id}:

{qa}

{note}
Carry on with the task on {branch} in {wt}, and commit there citing {id}. End as before: a
"""+_prompts.FOUND_CLAUSE+""" line for each piece of work you find but don't do, then `RESULT: done`,
`RESULT: blocked — <why>`, or new `QUESTION:` lines and `RESULT: asking`.
"""


MERGE_CHECKED = ("when you finish, the dispatcher checks your merge as that round said (a clean worktree, a merge "
                 "commit with the base's tip as a parent, no conflict markers left, a branch that merges cleanly), "
                 "and a miss blocks the task.")

ANSWER_CONFLICT = " You asked in conflict round {n}: " + MERGE_CHECKED

LIMIT_CONFLICT = "It stopped in conflict round {n}: " + MERGE_CHECKED + "\n"


def answer_lines(t, conflict=None):
    """Retry-prompt lines for a fresh worker on a task whose question a human answered; with the
    question's conflict context (asked_conflict()), the conflict round's instructions too."""
    return (f"An earlier attempt on this branch stopped to ask a human, who answered:\n\n{qa_text(t)}\n\n"
            f"{ANSWER_NOTE}\n" + (conflict_round_lines(conflict) if conflict else ""))


def conflict_round_lines(conflict):
    return ("The round it stopped in: the branch conflicts with its base, which moved since the work "
            f"started.\n\n{conflict.get('body') or ''}\n")


def asked_conflict(t):
    """The conflict context (conflict_context()) of t's last question, if a conflict round asked
    it, else None."""
    row = next((r for r in reversed(_history.read()) if r.get("event") == "question" and r.get("task") == t["id"]),
               None)
    ctx = (row or {}).get("conflict")
    return ctx if isinstance(ctx, dict) and ctx.get("found") else None


def limited_conflict(lim):
    """The conflict context (conflict_context()) on a `limited` row whose step is a conflict round,
    else None: the restarted run's merge gets that round's checks (T-185)."""
    ctx = (lim or {}).get("conflict")
    if not str((lim or {}).get("step") or "").startswith("conflict ") or not isinstance(ctx, dict):
        return None
    return ctx if ctx.get("found") else None


def park(t, info, wt, branch, pubs):
    """A worker ended `RESULT: asking`: set t blocked with its questions in Notes and an `asking:`
    mark, record a `question` event. Worktree and branch stay. Caller holds the state lock."""
    qs, session = info.get("questions") or [], info.get("session") or NO_SESSION
    cur = _tasks.load(_config.ITEMS)[t["id"]]
    cur["status"], cur["asking"] = "blocked", session
    cur.pop("answered", None)
    _worker.add_note(cur, f"asking: {len(qs)} question(s) below; a human answers with `ergon answer {t['id']}`. "
             f"{_conflicts.kept_note(wt, branch, pubs)} (log {info.get('log')}"
             + (f", `claude --resume {session}` in {wt}" if session != NO_SESSION and info.get("cli") != "codex" else "") + ")")
    for q, opts in qs:
        _worker.add_note(cur, question_note(q, opts), who="question")
    _tasks.dump(cur, _tasks.TASK_KEYS)
    _history.record("question", t, questions=[{"text": q, "options": o} for q, o in qs],
                    session=info.get("session"), log=info.get("log"), tier=t["tier"],
                    **({"conflict": info["conflict"]} if info.get("conflict") else {}))
