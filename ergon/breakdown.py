"""Breakdown: an approved epic broken down into proposed tasks by a read-only agent."""
import datetime
import re
import sys
import time

from . import budget as _budget
from . import concepts as _concepts
from . import config as _config
from . import runner as _runner
from . import gates as _gates
from . import gitops as _gitops
from . import history as _history
from . import limits as _limits
from . import nested as _nested
from . import policies as _policies
from . import prompts as _prompts
from . import questions as _questions
from . import tasks as _tasks
from . import worker as _worker


# ---------- breakdown ----------
# An approved epic is broken down into tasks by one headless `claude -p --agent task-breakdown`
# (opus) in the main checkout. It is read-only: its tools are Read, Grep, Glob and Bash. The
# permission mode is dontAsk, so only the read-only commands in BREAKDOWN_ALLOW run and every
# other call is denied. The guard hook runs in read-only mode (`hook guard --read-only`, on every
# tool): it refuses any tool but Read/Grep/Glob and any Bash that may write, whatever the allowlist
# let through. If the checkout's `git status` changed during the run, nothing is filed. The agent writes no tracker state. It
# replies with TASK blocks, and the dispatcher files each block that passes `check`'s rules as
# a `proposed` task in the epic, with source `breakdown E-NNN`. A malformed block is refused
# with a warning and never repaired. Running it again only adds tasks: nothing existing is
# edited. Dispatch runs it once per approved open epic with no tasks (a `breakdown` history row
# marks it run); `ergon breakdown E-NNN` runs it again by hand.

BREAKDOWN_AGENT = "task-breakdown"
BREAKDOWN_ALLOW = ["Read", "Grep", "Glob"] + [f"Bash({c}:*)" for c in (
    "git log", "git show", "git diff", "git grep", "git ls-files", "git blame", "git status",
    "ergon show", "ergon next", "ergon check", "ls", "cat", "head", "tail", "wc", "grep")]
BREAKDOWN_DENY = ["Edit", "Write", "MultiEdit", "NotebookEdit", "WebFetch", "WebSearch", "Task", "Agent"]
BREAKDOWN_MAX = 30  # TASK blocks filed per run; past that every block is refused
BREAKDOWN_SOURCE = "breakdown {eid}"
BLOCK_START = re.compile(r"^\W*TASK:[ \t]*(.*?)[ \t*`]*$")
BLOCK_END = re.compile(r"^\W*END TASK\W*$")
BLOCK_FIELDS = ("tier", "tier_why", "effort", "category", "single", "touches", "depends")
BLOCK_OPTIONAL = ("category", "single", "effort")
BLOCK_SECTIONS = ("what", "done when", "commands", "options", "notes")
BLOCK_OPTIONS = (2, 4)  # a feature block's number of options, at least and at most
BLOCK_TITLE_MAX = 120  # a TASK block's title, in characters; agents/task-breakdown.md states it (T-308)

# A TASK block as the breakdown agent writes one; the diagnosis agent (diagnose.py) writes its fix the same way.
BLOCK_FORMAT = """TASK: <title: what changes, one line>
tier: <easy | medium | hard | human>
tier_why: <one line: why that tier>
effort: <optional provider effort level for the worker>
category: <feature | bugfix | refactor | chore; empty reads as feature>
single: <a feature with one variant only (see below): why no second variant meets the rule; else leave the line out>
touches: <comma-separated paths or names it changes; may be empty; a function the concept map lists can be named as <path>/::<fn>>
depends: <comma-separated numbers of earlier blocks in this reply, or existing T-NNN IDs; may be empty>
## What
<the change, citing file:line>
## Done when
<outcomes a reviewer can check>

## Commands   (human tier only; omit for other tiers)
<human tier only: one fenced shell block with a comment above each command, or one sentence if none apply>
## Options   (a feature only, and only when two or more variants meet the rule; else leave it out)
Crux: <one line: what the choice turns on; it names no option>
- minimal: <the smallest change that meets the goal, one line>
  Optimizes for: <what it makes best>
  Gives up: <what it costs>
  Regret if: <what would make a human wish for another lens>
- durable: <approach>
  Optimizes for: <…>
  Gives up: <…>
  Regret if: <…>
- operator: <approach, same three fields>
- risk: <approach, same three fields>
- defer: <what happens if nothing is built now, same three fields>
END TASK
"""

BREAKDOWN_PROMPT = """Break down epic {eid} into tasks.

You run in the main checkout, {home}, and you are read-only. The dispatcher files your TASK blocks
as `proposed` tasks in {eid} with `source: breakdown {eid}`. A human approves each one before it runs.
{again}
The epic's brief ({path}), without its `## Notes`:

{brief}
{rules}{policies}{protect}{companions}{uses}
{existing}

First check the brief's `## Why` and `## When it's done`. If either is empty (no heading, or nothing but
blank lines under it), write no TASK blocks: ask the human instead. Write one `QUESTION: <the question>`
line per question, each followed by one `OPTIONS: <a> | <b> | …` line of at most 4 peer suggestions drawn
from the brief and the code, none marked or ranked above another (the human may answer in their own words
instead), and end with `RESULT: asking — <one line: which sections are empty>` as your last line. With
either section empty nothing is filed, whatever you reply.

Otherwise plan tasks that together make every "When it's done" item true. Write one block per task, in the
order they should land, and end with `RESULT: done` as your last line. If the brief can't be broken down as
it stands, write no blocks and end with `RESULT: blocked — <what a human must settle>` (with QUESTION: /
OPTIONS: lines before it, as above, when a human's answer would settle it). Each block is exactly this:

{block}

Under an option's three fields you may add optional fact fields, each an indented `<Label>: <text>`
line, in this order: `Size:` (its estimated size, a count like `~120 lines`), `Complexity:`,
`Uncertainty:` and `Reuse:` (each `n/5`: how intricate it is, how much could go wrong or how sure
the estimates are, how much of it already exists), `Example strength:` (a concrete situation where its strength pays off),
`Example weakness:` (one where its weakness bites), `Touches:`, `Tier fit:`, `Leaves behind:`,
`Undo cost:`, `Upgrade path:`, `Assumes:`, `Checked:`, `Precedent:` (a `path:line` that must exist),
`You'll notice:` and `Done when changes:`. The `Crux:` line may carry an indented `Settled by:` line under it
(the fact whose answer picks the option). Every one is optional: leave out what you don't know, and
never write a label with no text. Write facts you can point at, not opinions. For each `Assumes:`, run
a check of your own (a grep, reading the code, `git log`) and write under `Checked:` what you ran and
what it showed: put the command in backticks or give the `file:line` you read. Fact fields don't count toward an option's length.

Judge every feature block by the smallest-thing rule: "{rule}" If one variant meets
it, write that one in `## What`, give the block a `single:` line saying why no second variant meets the
rule, and leave `## Options` out: a human approves it as usual. Only when two or more variants meet it and
the pick is a genuine human decision, write those variants as `## Options` (and no `single:` line); most
real choices are minimal vs durable. A bugfix, refactor or chore block needs neither.

`## Options` is a `Crux:` line and 2 to 4 lens options (`- <lens>: <approach>`, each with `Optimizes for:`,
`Gives up:` and `Regret if:` lines), at most one per lens, written in the order minimal, durable, operator,
risk, defer. The lenses are peers: the crux names no option, no option is marked or ranked, and a block
that favours one option in its wording (fact fields included) is refused. No option may be under half the median option's length. Every
option stays within the epic's Goal and Constraints. An old numbered list is refused. Blocks are numbered 1, 2, 3, … in the order you write them, and `depends` may name only an earlier
block. Each block is checked as `ergon check` would check it. A block with a title over {title_max} characters
an unknown, missing or repeated field, an empty tier_why (or one holding ` #`
or wrapped in `[...]`), an invalid effort level name, a tier below a `[[protect]]` minimum for a path it touches, an unknown category, a touches:
entry holding `[`, `]` or `#`, a depends: entry that isn't an earlier block or an existing undropped T-NNN, a feature
with neither `## Options` nor a `single:` line, one with both, a `single:` line that is empty, an `## Options` section that breaks the lens rules (or has a `Chosen:` line, a fact field
or `Settled by:` with no text, a `Combines with:` line, or a `Precedent:`
`path:line` that isn't in the checkout), an unknown or
repeated `## ` section, a single-`#` heading, an empty What or Done when, or a missing END TASK line is refused and
never repaired. So is a block that depends on a refused one. At most
{max} blocks are filed.
"""


def breakdown_agent():
    """Load the task-breakdown agent. Keep its four read-only tools even with an override."""
    path = _config.agent_file(BREAKDOWN_AGENT)
    m = _tasks.parse(path)
    route = _runner.resolve("hard", fallback=m.get("model"))
    return {"description": m["description"], "model": route.model, "prompt": m["_body"].strip(),
            "tools": ["Read", "Grep", "Glob", "Bash"]}


def breakdown_rows(eid=None):
    """The history's `breakdown` rows (of one epic, with eid)."""
    return [r for r in _history.read() if r.get("event") == "breakdown" and (not eid or r.get("epic") == eid)]


def breakdown_candidates(tasks, epics, apr=None):
    """Epics dispatch breaks down: open, approved (or from before approvals: epic_problem), with
    no task at all (a dropped one counts: someone looked), and either never broken down before or
    answered since a breakdown asked (rebreak)."""
    rows = {}
    for r in breakdown_rows():
        if not r.get("interrupted"):
            rows.setdefault(r.get("epic"), []).append(r)
    have = {t.get("epic") for t in tasks.values()}
    return [e for _, e in sorted(epics.items()) if e.get("status") == "open" and e["id"] not in have
            and (e["id"] not in rows or rebreak(e, rows[e["id"]])) and not _tasks.epic_problem(e, apr)]


def rebreak(e, rows):
    """Is epic e, broken down before (its history `breakdown` rows, oldest first), to be broken down
    again? Only once a run asked (a row with `asked`: the brief's Why or When it's done was empty),
    both sections are now filled, and the brief's digest differs from every asked row's: one
    automatic re-run per answered brief (T-289). An epic with no asked row stays as it was (never
    again by itself). A non-asked row after the first asked one doesn't rule the epic out by being
    non-asked, but a run of this same brief since then did read the answers, so it isn't re-run."""
    first = next((n for n, r in enumerate(rows) if r.get("asked")), None)
    if first is None or _tasks.empty_answers(e):
        return False
    digest = _tasks.brief_digest(e)
    return all(r.get("digest") != digest for r in rows[first:])


def protect_text():
    if not _config.PROTECT:
        return ""
    return ("\nProtected paths ([[protect]]): a task touching one needs at least that tier.\n"
            + "".join(f"- {', '.join(pr['touches'])}: {pr['min_tier']}+" + (f" ({pr['note']})" if pr["note"] else "")
                      + "\n" for pr in _config.PROTECT))


def uses_text():
    """The concept map's `uses` links, for the agent to set `depends:` from; '' with no map or no links."""
    if not _config.CONCEPTS:
        return ""
    cmap, _ = _concepts.read_map()  # never raises; its `uses` name only components in the map
    rows = [f"- {c['id']} uses {', '.join(c['uses'])}\n" for c in cmap["components"].values() if c["uses"]]
    if not rows:
        return ""
    return (f"\nThe concept map ({_config.CONCEPTS.relative_to(_config.HOME)}) lists each component's files. "
            "Some components use others.\nWhen one task's components use another task's components, give the first "
            "a `depends:` on the second,\nunless the brief gives a reason not to. Write the second task's block first, "
            "or name its existing T-NNN.\n" + "".join(rows))


def existing_text(eid, tasks):
    """The tasks a breakdown must not repeat: the epic's own (any status), then every other open task."""
    def row(t):
        return (f"- {t['id']} [{t.get('status')}, {t.get('tier')}{', ' + t['epic'] if t.get('epic') else ''}] "
                f"{t.get('title')}" + (f" (touches: {', '.join(t['touches'])})" if t.get("touches") else ""))
    own = [t for _, t in sorted(tasks.items()) if t.get("epic") == eid]
    other = [t for _, t in sorted(tasks.items()) if t.get("epic") != eid and t.get("status") not in ("done", "dropped")]
    out = f"Tasks already in {eid}: add only what is missing, never repeat or edit these:\n"
    out += "\n".join(row(t) for t in own) if own else "(none yet)"
    out += "\n\nOther open tasks in the tracker (don't duplicate them; depend on one by its ID if it must land first):\n"
    out += "\n".join(row(t) for t in other) if other else "(none)"
    return out + "\n"


def breakdown_prompt(e, tasks):
    rules, pol = _worker.worker_rules(), _policies.policies_text()
    comps = "".join(f"- {c['name']}: name it in touches: for a change to that repo\n" for c in _config.COMPANIONS)
    again = breakdown_rows(e["id"])
    brief, notes = _worker.brief_and_notes(e["_path"].read_text())  # Notes are context, not the brief (T-478)
    return BREAKDOWN_PROMPT.format(
        eid=e["id"], home=_config.HOME, path=e["_path"].relative_to(_config.HOME),
        brief=(brief + "\n" + _worker.notes_block(notes, "epic")) if notes else brief,  # its Notes after, as context
        again=(f"\nThis epic was broken down {len(again)} time(s) before. Only add tasks it still needs.\n" if again else ""),
        rules=f"\nThe project's worker rules, which every task's worker follows:\n\n{rules}\n" if rules else "",
        policies=_prompts.REVIEW_POLICIES.format(policies=pol).replace("Do not raise a finding one of them settles",
                                                                "Don't propose a task one of them rules out") if pol else "",
        protect=protect_text(), companions=f"\nCompanion repos:\n{comps}" if comps else "", uses=uses_text(),
        existing=existing_text(e["id"], tasks), max=BREAKDOWN_MAX, title_max=BLOCK_TITLE_MAX,
        rule=_prompts.SMALLEST_RULE, block=BLOCK_FORMAT)


def split_list(val):
    val = val.strip()
    if val.startswith("[") and val.endswith("]"):
        val = val[1:-1]
    return [x.strip().strip("`") for x in val.split(",") if x.strip().strip("`")]


def parse_blocks(text):
    """The TASK blocks of a breakdown's reply: [(number, fields, why it's malformed or None)],
    numbered from 1 in reply order (a malformed block's fields hold only its `title`). A block
    runs from a `TASK:` line to an `END TASK` line;
    one with no END TASK before the next TASK: (or the reply's end) is malformed. Fields are
    `title`, the BLOCK_FIELDS, and the What / Done when / Notes sections. Nothing is repaired."""
    out, cur, lines, n = [], None, [], 0

    def close(ended):
        fields, why = parse_block(cur, lines) if ended else (None, "no END TASK line")
        out.append((n, fields or {"title": " ".join(cur.split())}, why))  # a refused block keeps its title

    for l in text.replace("\r\n", "\n").split("\n"):
        m = BLOCK_START.match(l)
        if m:
            if cur is not None:
                close(False)
            n += 1
            cur, lines = m.group(1), []
        elif cur is not None and BLOCK_END.match(l):
            close(True)
            cur = None
        elif cur is not None:
            lines.append(l)
    if cur is not None:
        close(False)
    return out


def parse_block(title, lines):
    """(fields, None) or (None, why it's malformed) for one TASK block's title and lines."""
    f, section, seen = {"title": " ".join(title.split())}, None, set()
    # what the brief digest splits sections on (tasks.headings): none in a fence or an HTML block (T-515)
    for l, name in _tasks.headings(lines):
        h = _tasks.HEADING.match(l) if name is not None else None
        if h and not l.startswith("##"):
            return None, f"a `# ` heading ({l.strip()[:60]!r}) would end the task's What or Done when"
        if h:
            section = h.group(1).strip().lower()
            if section not in BLOCK_SECTIONS:
                return None, f"unknown section `## {h.group(1).strip()}`"
            if section in f:
                return None, f"two `## {h.group(1).strip()}` sections"
            f[section] = []
            continue
        if section:
            f[section].append(l)
            continue
        if not l.strip():
            continue
        m = re.match(r"^\s*([A-Za-z_]+)\s*:(.*)$", l)
        if not m:
            return None, f"a line before `## What` that isn't a field: {l.strip()[:60]!r}"
        key = m.group(1).lower()
        if key not in BLOCK_FIELDS:
            return None, f"unknown field `{m.group(1)}:` (only {', '.join(BLOCK_FIELDS)})"
        if key in seen:
            return None, f"`{key}:` given twice"
        seen.add(key)
        f[key] = m.group(2).strip()
    for s in BLOCK_SECTIONS:
        if s in f:
            f[s] = _tasks.normalised("\n".join(f[s]))
    return f, None


def check_block(n, f, tasks, ids, refused):
    """Why block n mustn't be filed, or None: `check`'s rules for a new proposed task. ids: block
    number -> the ID it will get (earlier blocks that passed); refused: numbers refused so far."""
    title = f.get("title") or ""
    if not title:
        return "no title on the TASK: line"
    if len(title) > BLOCK_TITLE_MAX:
        return f"title is {len(title)} characters (at most {BLOCK_TITLE_MAX})"
    for k in BLOCK_FIELDS:
        if k not in f and k not in BLOCK_OPTIONAL:
            return f"no `{k}:` line"
    f["tier"] = _config.difficulty(f["tier"])
    if f["tier"] not in _tasks.TIERS:
        return f"tier {f['tier']!r} not in {_tasks.TIERS}"
    if "effort" in f and not _config.effort_level(f["effort"]):
        return "effort must be a level name"
    if not f["tier_why"]:
        return "empty tier_why"
    if re.search(r"(?:^|\s)#", f["tier_why"]) or (f["tier_why"].startswith("[") and f["tier_why"].endswith("]")):
        return "tier_why would not survive frontmatter (a ` #` starts a comment, `[...]` a list)"
    if not f.get("what"):
        return "empty or missing `## What`"
    if not f.get("done when"):
        return "empty or missing `## Done when`"
    # Commands belong only to human briefs; they are advice, never executable input.
    if f["tier"] == "human" and not f.get("commands"):
        return "empty or missing `## Commands`"
    if f["tier"] != "human" and "commands" in f:
        return "`## Commands` is only for human tasks"
    cat = f.get("category", "").strip().lower() or "feature"
    if cat not in _tasks.CATEGORIES:
        return f"category {f['category']!r} not in {_tasks.CATEGORIES}"
    f["_category"] = cat
    text = f.get("options", "")
    if any(l.strip().startswith("Chosen:") for l in text.split("\n")):
        return "`## Options` has a `Chosen:` line (a human chooses)"
    f["_lens"] = None
    if text:
        if not _tasks.is_lens_section(text):
            return ("`## Options` is not in lens format (a `Crux:` line, then `- <lens>: <approach>` bullets "
                    "with their fields); an old numbered list is refused")
        crux, entries = _tasks.parse_lens(text)
        problems = _tasks.lens_problems(crux, entries)
        if problems:
            return f"`## Options`: {problems[0]}"
        f["_lens"] = (crux, entries)
    f["_single"] = None
    if "single" in f:  # T-349: one variant meets the smallest-thing rule
        if text:
            return "a block with `## Options` has a `single:` line: it is one variant or a choice of several, not both"
        why = _tasks.single_problems(f["single"])
        if why:
            return why[0]
        f["_single"] = " ".join(f["single"].split())
    elif cat == "feature" and not text:
        return (f"a feature block needs a `single:` line (why no second variant meets the smallest-thing rule) "
                f"or, when two or more do, {BLOCK_OPTIONS[0]} to {BLOCK_OPTIONS[1]} options under `## Options`; it has neither")
    touches = split_list(f["touches"])
    if any(re.search(r"[\[\]#]", x) for x in touches):
        return f"a touches: entry holds `[`, `]` or `#`: {f['touches']}"
    why = _tasks.protect_problems({"tier": f["tier"], "touches": touches})
    if why:
        return why[0]
    deps = []
    for d in split_list(f["depends"]):
        if re.fullmatch(r"#?\d+", d):
            k = int(d.lstrip("#"))
            if k >= n:
                return f"depends on block {k}, which isn't an earlier block"
            if k in refused:
                return f"depends on block {k}, which was refused"
            if k not in ids:
                return f"depends on block {k}, which doesn't exist"
            deps.append(ids[k])
        elif re.fullmatch(r"T-\d{3,}", d):
            if d not in tasks:
                return f"depends on {d}, which doesn't exist"
            if tasks[d].get("status") == "dropped":
                return f"depends on {d}, which is dropped"
            deps.append(d)
        else:
            return f"depends: {d!r} is neither a block number nor a T-NNN ID"
    f["_touches"], f["_depends"] = touches, list(dict.fromkeys(deps))
    return None


def checkout_state():
    """What a read-only breakdown must leave as it found it: the `git status` (untracked files
    included) of the main checkout, minus the state folder, which dispatch itself writes
    meanwhile, and of each companion checkout."""
    try:
        state = _config.STATE.resolve().relative_to(_config.HOME.resolve()).as_posix() + "/"
    except ValueError:
        state = None
    out = []
    for name, repo in [("", _config.HOME)] + [(c["name"], c["path"]) for c in _config.COMPANIONS if _nested.has_checkout(c)]:
        st = _gitops.git("status", "--porcelain", "--untracked-files=all", raw=True, cwd=repo)
        out += [f"{name}:{l}" for l in st.splitlines()
                if l.strip() and not (not name and state and l[3:].startswith(state))]
    return sorted(out)


def run_breakdown(e, args, by="breakdown", gate=None, sync=None):
    """One breakdown of epic e: run the agent, then file what passes. Returns info: verdict
    (`done` / `blocked`), reason, cost, seconds, log, filed [(id, title)], refused [(n, title,
    why)]. Records the `breakdown` history row. Never raises. sync(), if given, runs just before
    the state lock is taken to file; gate(), if given, runs under it and returns why not to file
    anything, or None."""
    start = time.monotonic()
    info = {"epic": e["id"], "filed": [], "refused": [], "cost": 0}
    folder = _config.RUNS / "breakdown"
    folder.mkdir(parents=True, exist_ok=True)
    log = folder / f"{e['id']}-{datetime.datetime.now():%Y%m%d-%H%M%S}.json"
    info["log"] = log.relative_to(_config.HOME)
    try:
        verdict, why = _run_breakdown(e, args, log, info, gate, sync)
    except Exception as err:  # noqa: BLE001 - a breakdown never takes dispatch down
        verdict, why = "blocked", f"breakdown crashed: {err}"
    info.update(verdict=verdict, reason=why, seconds=round(time.monotonic() - start, 1))
    extra = {}
    try:  # the brief this run read: an answered epic is broken down again once per new brief (T-289)
        extra["digest"] = _tasks.brief_digest(e)
    except Exception:  # noqa: BLE001 - a row without it only means no automatic re-run
        pass
    if info.get("asked"):
        extra["asked"] = info["asked"]
    if info.get("questions"):
        extra["questions"] = [{"text": q, "options": opts} for q, opts in info["questions"]]
    if info.get("offline") or (info.get("limited") or {}).get("cli") == "codex":
        extra["interrupted"] = True
    _history.record("breakdown", e, by=by, verdict=verdict, reason=why or None, cost=info["cost"],
                    seconds=info["seconds"], log=info["log"], session=info.get("session"),
                    filed=[i for i, _ in info["filed"]], refused=[f"block {n}: {w}" for n, _, w in info["refused"]],
                    **extra)
    return info


def _run_breakdown(e, args, log, info, gate, sync):
    tasks = _tasks.load(_config.ITEMS)
    missing = _tasks.empty_answers(e)
    if missing:
        info["asked"] = missing
    agent = breakdown_agent()
    before = checkout_state()
    with _budget.tag("breakdown", e):
        result = _runner.agent("breakdown", breakdown_prompt(e, tasks), _config.HOME, args.timeout * 60, log,
                               agents={BREAKDOWN_AGENT: agent}, name=BREAKDOWN_AGENT, permission="dontAsk",
                               allow=BREAKDOWN_ALLOW, deny=BREAKDOWN_DENY,
                               settings=_worker.worker_settings(read_only=True),
                               budget=_budget.call_budget(args), route=_runner.resolve("hard"))
    info.update(offline=result.offline, limited=result.limited)
    if not (result.killed or result.invalid):
        info.update(cost=result.cost or 0, session=result.session)
    if result.failure:
        return "blocked", result.failure
    text = result.text
    try:
        changed = checkout_state() != before
    except _gitops.GitError as err:
        return "blocked", f"couldn't check the checkout after the breakdown: {err}"
    if changed:
        return "blocked", f"the checkout's `git status` changed during the breakdown (it must stay read-only); nothing filed"
    found = re.findall(r"^\W*RESULT:\s*(done|blocked|asking)\b[\s—:–-]*(.*)$", text, re.M)
    if not found:
        return "blocked", "breakdown ended without a RESULT line; nothing filed"
    if found[-1][0] != "done" or missing:
        info["questions"] = _questions.parse_questions(text)
    if found[-1][0] != "done":
        n = len(info["questions"])
        return "blocked", (_worker.md_trim(found[-1][1].strip(" *`"))
                           or (f"{n} question(s) for a human" if n else "(no reason given)"))
    if missing:
        return "blocked", (f"the brief's {' and '.join(missing)} {'is' if len(missing) == 1 else 'are'} empty; "
                           f"nothing filed until a human fills {'it' if len(missing) == 1 else 'them'}")
    blocks = parse_blocks(text)
    if not blocks:
        return "blocked", "breakdown ended `RESULT: done` with no TASK block"
    if sync:
        sync()
    with _gitops.state_lock("breakdown"):
        why = gate() if gate else None
        if why:
            return "blocked", why
        epics = _tasks.load(_config.EPICS)
        cur = epics.get(e["id"])
        why = _tasks.epic_problem(cur, _gitops.approvals()) if cur else f"epic {e['id']} is gone"
        if not why and cur.get("status") != "open":
            why = f"epic {e['id']} is {cur.get('status')}"
        if why:
            return "blocked", f"{why}; nothing filed"
        file_blocks(cur, blocks, info)
    if not info["filed"]:
        return "blocked", f"every one of {len(blocks)} TASK block(s) was refused"
    return "done", ""


def file_blocks(e, blocks, info):
    """File each block that passes check_block as a proposed task of epic e, in reply order;
    refused blocks go to info["refused"]. Caller holds the state lock."""
    tasks, ids, refused = _tasks.load(_config.ITEMS), {}, set()
    for n, f, why in blocks:
        title = (f or {}).get("title") or "(no title)"
        if not why and n > BREAKDOWN_MAX:
            why = f"past the first {BREAKDOWN_MAX} blocks"
        why = why or check_block(n, f, tasks, ids, refused)
        if why:
            refused.add(n)
            info["refused"].append((n, title, why))
            continue
        tid = _tasks.next_id(_config.ITEMS, "T")
        body = (f"\n## What\n{f['what']}\n\n## Done when\n{f['done when']}\n"
                + (f"\n## Commands\n{f['commands']}\n" if f.get("commands") else "")
                + (_tasks.lens_section(*f["_lens"]) if f["_lens"] else "") + "\n## Notes\n"
                + (f"{f['notes']}\n" if f.get("notes") else ""))
        source = BREAKDOWN_SOURCE.format(eid=e["id"])
        meta = {"id": tid, "title": title, "tier": f["tier"], "category": f["_category"], "status": "proposed", "epic": e["id"],
                "depends": f["_depends"], "touches": f["_touches"], "source": source,
                "created": _tasks.today(), "approved": "", "tier_why": f["tier_why"],
                "_path": e["_path"].parent / f"{tid}-{_tasks.slug(title)}.md", "_body": body}
        if f.get("effort"):
            meta["effort"] = f["effort"]
        if f.get("_single"):
            meta[_tasks.SINGLE_KEY] = f["_single"]
        _tasks.preset_follow_ups(meta)  # T-498: a feature block gets follow_ups_default
        _tasks.dump(meta, _tasks.TASK_KEYS)
        _history.record("created", meta, tier=meta["tier"], title=title, source=source, by="breakdown")
        tasks[tid] = meta
        ids[n] = tid
        info["filed"].append((tid, title))


def print_breakdown(info, indent="  "):
    eid = info["epic"]
    for tid, title in info["filed"]:
        print(f"{indent}proposed {tid}  (breakdown {eid})  {title}")
    for n, title, why in info["refused"]:
        print(f"{indent}warning: breakdown {eid} block {n} refused ({title}): {why}")
    print(f"{indent}breakdown {eid}  {info['verdict']}: {len(info['filed'])} proposed, {len(info['refused'])} refused, "
          f"${info['cost']:.2f}{share(info['cost'])}" + (f"; {info['reason']}" if info.get("reason") else "") + f" (log {info['log']})",
          flush=True)
    if info.get("asked"):
        print(f"{indent}  empty in the brief: {', '.join(info['asked'])}. Fill them in {eid}'s brief (and approve it "
              f"again where approvals are signed): dispatch then breaks it down again by itself, or run "
              f"`ergon breakdown {eid}`")
    for q, opts in info.get("questions") or []:
        print(f"{indent}  question: {q}")
        for o in opts:
            print(f"{indent}    - {o}")


def breakdown(args):
    """`ergon breakdown E-NNN`: break an approved open epic down now, whether or not it has tasks."""
    epics = _tasks.load(_config.EPICS)
    e = epics.get(args.id)
    if not e:
        raise SystemExit(f"no such epic: {args.id}")
    why = _tasks.epic_problem(e, _gitops.approvals())
    if why:
        raise SystemExit(f"refused: {why}; a breakdown runs only on an approved epic")
    if e.get("status") != "open":
        raise SystemExit(f"refused: epic {args.id} is {e.get('status')}, not open")
    _config.RUNS.mkdir(exist_ok=True)
    print(f"breakdown {args.id}: asking {breakdown_agent()['model']} (read-only, in {_config.HOME})"
          + f", rolling cap {_budget.cap_text(_budget.amount(_budget.call_budget(args)))}", flush=True)
    info = run_breakdown(e, args)
    print_breakdown(info, indent="")
    if info["filed"]:
        print(f"review and approve them from your own terminal: ergon review, then ergon approve {args.id}")
    if info["verdict"] != "done":
        sys.exit(1)


def share(cost, per=None):
    """' (≈ 6.3% of the 5-hour limit)' for a cost at the pooled rate (limits.rate()); '' before any
    measurement. Every line that prints a spend in dollars appends this."""
    per = _limits.rate()[0] if per is None else per
    return "" if per is None else f" (≈ {_limits.pct(cost, per)} of the 5-hour limit)"


def print_limit(results, window):
    """Each task's cost as a share of the 5-hour limit, at the pooled rate (limits.rate()), after
    this run's own reading of the window. Nothing before any measurement (an API key, probes off)."""
    per, runs = _limits.rate()
    if window:
        moved = round(100 * (window["after"] - window["before"]))
        print(f"5-hour limit: {100 * window['before']:.0f}% → {100 * window['after']:.0f}% over this run"
              + (f" (+{moved} points, with anything else on your plan meanwhile)" if window["same"]
                 else " (the window reset during the run, so this run gives no rate)"))
    claude = [row for row in results if row[3].get("cli", "claude") == "claude"]
    if per is None or not claude:
        return
    print(f"each task's share at {per:.1f}% per $ (measured over {runs} run{'s' if runs != 1 else ''}):")
    for t, verdict, _, info in sorted(claude, key=lambda r: -r[3].get("cost", 0)):
        cost = info.get("cost", 0)
        print(f"  {t['id']}  {verdict:<8}{'$%.2f' % cost:>8}  ≈ {_limits.pct(cost, per):>6} of the 5-hour limit  {t['title']}")


def obsidian_write_back(dry=False):
    """T-156's write-back step (not intake) when [obsidian] sets write_back = true: tick the vault lines of
    done/dropped imported tasks. One `Obsidian:` line per change, one per line it couldn't find. Never in an
    agent shell. A failure only warns: it changes no task's status and not the run's exit code."""
    from . import obsidian as _obsidian
    try:
        cfg = _obsidian.settings()
        if cfg is None or not cfg["write_back"] or _gates.in_agent_shell():
            return
        results = _obsidian.tick(cfg, not dry)
    except (Exception, SystemExit) as e:
        print(f"warning: Obsidian write-back failed: {e}", flush=True)
        return
    for r in results:
        if r["outcome"] == "changed":
            print(f"Obsidian: {'would tick' if dry else 'ticked'} {r['id']} in {r['note']}")
            if dry:
                print(f"    - {r['old']}\n    + {r['new']}")
        elif r["outcome"] == "gone":
            print(f"Obsidian: couldn't find {r['id']}'s line in {r['note']}")
        else:
            print(f"Obsidian: {r['id']}: {r['note']} changed since it was read; skipped, run again")
