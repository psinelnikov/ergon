"""`ergon serve`: a read-only web view of the board and of each task.

Standard library only: a ThreadingHTTPServer that renders HTML with its CSS and JS inlined
(serve.css, serve.js next to this file), no external assets.

  /            the board: the top tasks by priority (score, cod, cod_why) and when they were last
               graded, the newest review verdicts, open work by status then priority (proposed tasks by epic), epics with
               progress, what waits on a human (approval, acceptance, answers), and live dispatch state
  /metrics     charts and tables: stats, review, human latency, lead time, tokens; ?epic=&since=&until=
  /review      what waits for approval, read before approving: the proposed epic briefs, a line
               per epic that has proposed tasks (linked, with their number), then the proposed
               tasks with no epic by tier, their priority ranking with each cod_why, a dependency
               map (inline SVG), a card per task, findings computed from files (missing
               citations and touches, empty Done when / tier_why / touches, dead depends), the
               quiz `ergon quiz` last wrote on them, minus questions whose task has changed since,
               and the `ergon approve` commands to copy. A proposed task of an epic is never here
               (T-886): its card, findings and commands are on its epic's page. The map still
               draws one as a dependency, linked to /t/T-NNN
  /live.json   tasks `doing`: elapsed time, round, share of the limits so far; the board polls it
  /e/E-NNN     one epic: a table of its tasks, then (with proposed tasks) the cards, Findings and
               approve commands /review shows, the same functions, and the quiz on those tasks.
               Then its replay timeline: a lane per task, a bar per phase from the journal,
               human waits hatched, a usage overlay, and a replay player (inline SVG, no libraries);
               its planned architecture before and after (the newest `ergon arch` file, drawn
               inline; the file itself is never served),
               and under Flow its diagrams (the newest `ergon diagram` file, drawn inline)
  /t/T-NNN     one task: its brief, frontmatter, every run and review from the history
               journal, the decisions its workers made without asking (DECIDED lines), transcript
               usage, links to the raw logs, `claude --resume` commands,
               and (with a concept map) the tasks it relates to, as `ergon related` lists them;
               for a task that changes something visible, its planned result (the newest
               `ergon mock` file, drawn escaped; /review's card folds it; the file is never served;
               a task with lens options gets each option's mock in its option's column);
               its flow diagrams (the newest `ergon diagram` file; /review's card folds them),
               marked stale once the brief changed
  /runs/NAME   one file directly inside <state>/runs/, as plain text
  /runs/breakdown/NAME   an epic breakdown's log (listed on the epic page)
  /runs/T-NNN-evidence/NAME   a worker's evidence file (images by type, the rest plain text)

The read-only guarantee:
- GET and HEAD only. Every other method, known or not, gets 405.
- No route writes anything, runs git or launches claude. Transcript summaries are cached in
  memory, never in <state>/runs/transcripts.json. /review's quiz is written beforehand by
  `ergon quiz` (cli.py); the page only reads that file and scores answers in the browser.
- Files are served from <state>/runs/ only, by bare name (no slash, no leading dot), and only
  when the resolved path is still a regular file directly in that folder. Anything else is 404.
- Task text is untrusted: every value is HTML-escaped, and the brief's markdown subset
  (headings, lists, code, bold) is applied to already-escaped text. No raw HTML passes through.
  Pages carry a CSP whose script and style sources are a per-response nonce, so an escaping
  slip still can't run a script.
- The Host header must be an IP literal or `localhost`, so a DNS-rebinding page can't read the
  board through the browser of someone who has it open.
- Loopback by default. Any other --bind prints a warning: there is no login.

One process serves one project, the one around PATH (default: the cwd). With no --port it takes
the first free port from 4300 up, so several projects' boards run side by side.
"""
import collections
import datetime
import errno
import hashlib
import html
import http.server
import ipaddress
import json
import os
import re
import secrets
import shlex
import shutil
import socket
import sys
import threading
import time
import urllib.parse
from pathlib import Path

from . import breakdown as _breakdown
from . import concepts as _concepts
from . import config as _config
from . import gitops as _gitops
from . import history as _history
from . import limits as _limits
from . import metrics as _metrics
from . import priority as _priority
from . import questions as _questions
from . import report as _report
from . import runner as _runner
from . import shared as _shared
from . import tasks as _tasks
from . import timeline as _timeline
from . import transcripts as _transcripts

DEFAULT_PORT = 4300
PORT_TRIES = 100  # with no --port: 4300 to 4399
LOG_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
EV_NAME = LOG_NAME
EV_DIR = re.compile(r"T-\d{3,}-evidence")
TASK_ID = re.compile(r"T-\d{3,}")
SESSION = re.compile(r"[A-Za-z0-9_-]{1,128}")
WARNING = ("ergon serve: WARNING: listening on {bind}, not loopback. There is no login: anyone who can "
           "reach this address reads every task brief, run log, cost and session ID. Bind only an "
           "interface you trust (a tailnet IP), never a public or shared network.")

_memo = {}  # transcript summaries by (path, size, mtime), for the life of the process
_memo_lock = threading.Lock()


# ---------- small helpers ----------

def esc(x):
    return html.escape("" if x is None else str(x), quote=True)


def is_loopback(host):
    host = (host or "").strip().strip("[]").lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def host_ok(header):
    """Is a Host header one a browser sends only when it was pointed at us directly: an IP
    literal or localhost, with or without a port? A DNS name is what a rebinding attack uses."""
    h = (header or "").strip().lower()
    if not h:
        return False
    if h.startswith("["):
        name, _, rest = h[1:].partition("]")
        if rest and not re.fullmatch(r":\d{1,5}", rest):
            return False
    else:
        name, _, port = h.partition(":") if h.count(":") == 1 else (h, "", "")
        if port and not port.isdigit():
            return False
    name = name.rstrip(".")
    if name == "localhost":
        return True
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        return False


def cat_span(t):
    """The task's category as a badge; empty or unknown reads as feature."""
    return f'<span class="tier cat">{esc(_tasks.category(t))}</span>'


def tier_key(t):
    tier = t.get("tier")
    return (_tasks.TIERS.index(tier) if tier in _tasks.TIERS else len(_tasks.TIERS), t["id"])


def prio_key(t, tasks):
    """_priority.sort_key, falling back to tier order for a task whose tier has no size."""
    try:
        return _priority.sort_key(t, tasks)
    except (KeyError, ValueError):
        return (3, *tier_key(t))  # after every scored task: sort_key's first part is 0, 1 or 2


def prio_score(t, tasks):
    try:
        return _priority.score(t, tasks)
    except KeyError:
        return None


GRADE_FILE = re.compile(r"grade-\d{8}-\d{6}\.json")
PRIORITY_TOP = 5
RECENT_REVIEWS = 8


def latest_grade():
    """(name, record) of the newest `ergon grade` record under <state>/runs/grade/, or (None, None)."""
    folder = _config.RUNS / "grade"
    try:
        names = sorted(p.name for p in folder.iterdir() if GRADE_FILE.fullmatch(p.name) and p.is_file())
    except OSError:
        return None, None
    for n in reversed(names):
        try:
            d = json.loads((folder / n).read_text(errors="replace"))
        except (OSError, ValueError):
            continue
        if isinstance(d, dict):
            return n, d
    return None, None


def grade_line():
    """A muted line saying when the newest grade ran, by which model, over how many tasks, at
    what share of the limits (estimated from its cost); or how to run one."""
    name, d = latest_grade()
    if d is None:
        return '<p class=muted>nothing graded yet: <code>ergon grade</code> sets each open task\'s cod</p>'
    scores = d.get("written") if isinstance(d.get("written"), (list, dict)) else d.get("scores")
    n = len(scores) if isinstance(scores, (list, dict)) else None
    return (f'<p class=muted>last graded {esc(d.get("generated"))}'
            + (f' by {esc(d.get("model"))}' if d.get("model") else "")
            + (f' · {n} task(s)' if n is not None else "")
            + f' · {esc(estimated(d))}'
            + f' · <code>{esc((_config.RUNS / "grade" / name).relative_to(_config.HOME).as_posix())}</code>'
            + ' · <code>ergon grade</code> grades new and changed tasks</p>')


def priority_table(ts, tasks, anchor=False):
    """Tasks ranked as `ergon next` would take them: score, cod (or ungraded), unblocks, cod_why.
    anchor: link each ID to its card on the same page instead of its task page."""
    o = ['<div class=table><table class=prio><thead><tr><th>#</th><th>task</th><th>tier</th><th>order</th><th>score</th>'
         '<th>cod</th><th class=hide-narrow>unblocks</th><th>why it matters</th></tr></thead><tbody>']
    for i, t in enumerate(ts, 1):
        sc = prio_score(t, tasks)
        graded = t.get("cod") not in (None, "")
        cod = f"{_priority.cod(t):g}" if graded else '<span class=muted>—</span>'
        why = (link_ids(esc(str(t.get("cod_why") or "")), tasks) or '<span class=muted>no cod_why</span>'
               if graded else '<span class=muted>not graded (neutral 50)</span>')
        href = f'#{esc(t["id"])}' if anchor else f'/t/{esc(t["id"])}'
        o.append(f'<tr><td class=num>{i}</td><td class="id mono"><a href="{href}">{esc(t["id"])}</a></td>'
                 f'<td><span class=tier>{esc(t.get("tier"))}</span></td>'
                 f'<td class=num>{esc(_tasks.order_text(t).removeprefix("order ")) or "—"}</td>'
                 f'<td class=num>{"—" if sc is None else f"{sc:.1f}"}</td><td class=num>{cod}</td>'
                 f'<td class="num hide-narrow">{_priority.unblocks(t, tasks) or ""}</td>'
                 f'<td class=why><b>{esc(t.get("title"))}</b>'
                 + f'<br>{why}</td></tr>')
    o.append("</tbody></table></div>")
    return "".join(o)


def last_review(trail):
    """' · review <verdict> (round N)' for a task's newest review row, or ''."""
    r = next((r for r in reversed(trail) if _history.reviewer_row(r)), None)
    if not r:
        return ""
    v = str(r.get("verdict") or "")
    return (f' <span class=flags>last review <b class="v-{esc(v)}">{esc(v)}</b>'
            f' (round {esc(r.get("round") or 1)})</span>')


def reviews_table(rows, tasks, limit=RECENT_REVIEWS):
    """The newest `review` journal rows, newest first: what the reviewer said about each round."""
    revs = [r for r in rows if _history.reviewer_row(r)][-limit:][::-1]
    if not revs:
        tiers = ", ".join(_config.REVIEW)
        return ('<p class=muted>no review has run yet: dispatch reviews a task\'s branch when '
                '<code>review</code> in .ergon/config.toml names its tier'
                + (f' (now: {esc(tiers)})' if tiers else " (now: none)") + '</p>')
    o = ['<div class=table><table><thead><tr><th>at</th><th>task</th><th>round</th><th>verdict</th>'
         '<th class=hide-narrow>reviewer</th><th>reason</th><th class=hide-narrow>log</th></tr></thead><tbody>']
    for r in revs:
        v = str(r.get("verdict") or "")
        tid = str(r.get("task") or "")
        task = (f'<a href="/t/{esc(tid)}">{esc(tid)}</a>' if tid in tasks else esc(tid))
        title = tasks.get(tid, {}).get("title")
        reason = link_ids(esc(r.get("reason") or ""), tasks) or '<span class=muted>—</span>'
        o.append(f'<tr><td class="muted mono">{esc(r.get("at"))}</td><td class="id mono">{task}</td>'
                 f'<td class=num>{esc(r.get("round") or 1)}</td><td class="v-{esc(v)}"><b>{esc(v)}</b></td>'
                 f'<td class=hide-narrow>{esc(r.get("reviewer"))}</td>'
                 f'<td class=why>{"<b>" + esc(title) + "</b><br>" if title else ""}{reason}</td>'
                 f'<td class=hide-narrow>{log_link(r.get("log"))}</td></tr>')
    o.append("</tbody></table></div>")
    return "".join(o)


def parse_at(at):
    try:
        return datetime.datetime.fromisoformat(str(at)).timestamp()
    except (TypeError, ValueError):
        return None


def use_list(use):
    """limits.items() of a use as a nested list: one item per provider, its models under it (T-821)."""
    out, open_sub = ["<ul class=use>"], False
    for depth, text in _limits.items(use):
        if depth and not open_sub:
            out[-1] = out[-1][:-len("</li>")] + "<ul>"
            open_sub = True
        elif not depth and open_sub:
            out.append("</ul></li>")
            open_sub = False
        out.append(f"<li>{esc(text)}</li>")
    return "".join(out) + ("</ul></li>" if open_sub else "") + "</ul>"


def estimated(d):
    """limits.text() of a file that records one call's dollar cost and its model (a grade, a
    journal entry): no window_call row names such a call, so its cost is estimated (T-821)."""
    return _limits.text(_limits.estimate(d.get("cost"), "claude", d.get("model")))


def secs(x):
    try:
        s = int(float(x))
    except (TypeError, ValueError):
        return ""
    h, m = s // 3600, s % 3600 // 60
    return f"{h}h {m:02d}m" if h else f"{m}m {s % 60:02d}s" if m else f"{s}s"


def link_ids(text_html, tasks):
    """T-NNN in already-escaped text, linked when the task exists."""
    return TASK_ID.sub(lambda m: f'<a href="/t/{m[0]}">{m[0]}</a>' if m[0] in tasks else m[0], text_html)


def log_href(path):
    """The /runs/ URL of a history `log` path (relative to the main checkout), or None when it
    isn't a file directly in <state>/runs/."""
    if not path:
        return None
    p = _history.log_path(path)
    parent = p.parent.resolve()
    if parent == (_config.RUNS / "breakdown").resolve() and LOG_NAME.fullmatch(p.name):
        return "/runs/breakdown/" + urllib.parse.quote(p.name)
    if parent != _config.RUNS.resolve() or not LOG_NAME.fullmatch(p.name):
        return None
    return "/runs/" + urllib.parse.quote(p.name)


def log_link(path):
    href = log_href(path)
    name = Path(str(path)).name if path else ""
    return f'<a href="{esc(href)}">{esc(name)}</a>' if href else esc(name)


def worktree_of(rows, tid):
    """The task worktree the latest `dispatched` row names, else the default place."""
    for r in reversed(rows):
        if r.get("event") == "dispatched" and r.get("worktree"):
            return _config.HOME / str(r["worktree"])
    return _config.WORKTREES / tid


def summary(session, wt):
    """Transcript usage of one session run in wt (its real path tried too), or None."""
    if not SESSION.fullmatch(str(session or "")):  # it names a file: no path parts from the journal
        return None
    with _memo_lock:
        for cwd in dict.fromkeys([str(wt), os.path.realpath(str(wt))]):
            s = _transcripts.session_summary(session, cwd, _memo)
            if s:
                return s
    return None


def newest_session(wt, since_ts):
    """The session of the newest transcript in wt's project folder written since since_ts."""
    best = None
    for cwd in dict.fromkeys([str(wt), os.path.realpath(str(wt))]):
        d = os.path.join(_transcripts.root(), _transcripts.project_name(cwd))
        try:
            names = [n for n in os.listdir(d) if n.endswith(".jsonl")]
        except OSError:
            continue
        for n in names:
            try:
                m = os.stat(os.path.join(d, n)).st_mtime
            except OSError:
                continue
            if (since_ts is None or m >= since_ts - 5) and (best is None or m > best[0]):
                best = (m, n[:-len(".jsonl")])
    return best[1] if best else None


# ---------- the data ----------

def asks(tasks):
    """Tasks parked on a worker's question, waiting for a human's reply: what the CLI review lists."""
    return sorted((t for t in tasks.values() if _tasks.is_asking(t)), key=lambda t: _tasks.id_key(t["id"]))


def needs_choice(t):
    """A proposed task whose `## Options` has no usable choice yet: approve waits on a human's pick."""
    return t["status"] == "proposed" and _tasks.choice_problem(t) is not None


def choices(tasks):
    return sorted((t for t in tasks.values() if needs_choice(t)), key=lambda t: _tasks.id_key(t["id"]))


def counts(tasks):
    return {"approval": sum(t["status"] == "proposed" for t in tasks.values()),
            "choice": len(choices(tasks)),
            "acceptance": sum(t["status"] == "review" for t in tasks.values()),
            "answer": len(asks(tasks))}


def options_html(t, page_open=False):
    """A task's `## Options`, none recommended, every chosen option marked with who and when, and
    commands to copy (one per option) while nothing is chosen. A
    numbered section is a numbered list. A lens-format one shows its crux and `Settled by:`, then
    its options side by side in LENSES order (lens_grid), each with its mock when the newest
    `ergon mock` file has one per option (option_mocks; open when page_open). '' without options.
    Read-only: the page takes no input."""
    if not _tasks.has_options(t):
        return ""
    opts, chosen = _tasks.options(t)
    tid = str(t["id"])
    o = ["<h3>Options</h3>"]

    def is_chosen(n, text):
        return bool(chosen) and bool(chosen["text"]) and (
            text.lens in chosen["lenses"] if isinstance(text, _tasks.LensOption) else chosen["option"] == n)

    def mark(n, text):
        return (f' <span class="tier chosen-mark">chosen by {esc(chosen["by"])} {esc(chosen["date"])}</span>'
                if is_chosen(n, text) else "")

    if opts.crux is not None:
        o.append(f"<p class=crux>Crux: {esc(opts.crux)}</p>")
        if opts.crux.settled_by is not None:
            o.append(f"<p class=settled>{_tasks.SETTLED_LABEL}: {esc(opts.crux.settled_by)}</p>")
        o.append(lens_grid(opts, is_chosen, mark, option_mocks(t, opts, page_open)))
    else:
        o.append("<ol class=options>")
        for n, text in enumerate(opts, 1):
            o.append(f'<li class="option{" chosen" if is_chosen(n, text) else ""}">{esc(text)}{mark(n, text)}</li>')
        o.append("</ol>")
    if chosen and chosen["option"] == "own":
        o.append(f'<p class="option chosen">own: {esc(chosen["text"])} '
                 f'<span class="tier chosen-mark">chosen by {esc(chosen["by"])} {esc(chosen["date"])}</span></p>')
    if chosen is None and t["status"] == "proposed" and TASK_ID.fullmatch(tid):
        o.append("<p class=muted>This page chooses nothing. From your own terminal:</p>")
        picks = [x.lens for x in opts] if opts.crux is not None else range(1, len(opts) + 1)
        cmds = [f"ergon choose {tid} {p}" for p in picks]
        o += [f"<code class=cmd>{esc(c)}</code>" for c in cmds]
    return "".join(o)


LENS_FULL_WIDTH_CHARS = 125  # the page's maximum width in average characters at the body font
LENS_STACK_LINES = 6  # a passage wrapping to this many narrow-column lines reads better full-width


def lens_grid_stacks(lens):
    """Do these lens options carry a passage long enough that side-by-side columns squeeze it into
    a wall of text? The estimate scales the page's full-width character count by the column count,
    so the same text stacks sooner in four columns than in two."""
    width = max(24, LENS_FULL_WIDTH_CHARS // max(1, len(lens)))
    lengths = []
    for x in lens:
        lengths.append(len(str(x)))
        lengths += [len(f.label) + 2 + len(getattr(x, f.key))
                    for f in _tasks.OPTION_FIELDS if getattr(x, f.key)]
    return any((n + width - 1) // width >= LENS_STACK_LINES for n in lengths)


def lens_grid(opts, is_chosen, mark, mocks=None):
    """Lens options side by side when their passages stay short: one <li> column per option in the
    order given (LENSES order), its `<lens>: <approach>` on top and then a cell per field that any
    option has, in OPTION_FIELDS order, empty where this option lacks it. serve.css lines the cells
    up into rows across the columns (a subgrid) on a wide screen and stacks the columns into a list
    on a narrow one. A set whose text is long (lens_grid_stacks) carries .stacked, which lays every
    option out full-width whatever the viewport. A measured field (OPTION_FIELDS' .measure) gets its
    measure as a .meas bar before its text: `n/m` fills n/m of it, a count the option's share of the
    biggest count any option gives. mocks, {lens: html} from option_mocks, adds a last row with each
    option's mock; when every field row is in use (the subgrid spans one row per field and the head)
    it goes in the last field cell."""
    lens = [x for x in opts if isinstance(x, _tasks.LensOption)]
    # T-549: Size is expected of every option, so its row always shows, labelled where an option has none.
    keys = [f for f in _tasks.OPTION_FIELDS if any(getattr(x, f.key) for x in lens) or f.required or f.key == "size"]
    own_row = len(keys) < len(_tasks.OPTION_FIELDS)
    tops = {}
    for f in keys:
        if f.measure == "count":
            vals = [m[0] for x in lens if (m := _tasks.measure(f, getattr(x, f.key, "")))]
            if vals:
                tops[f.key] = max(vals)

    def bar(f, v):
        """A measured field's .meas bar for v, or "" when v's measure doesn't read (lens_problems
        names it; the text still shows)."""
        m = _tasks.measure(f, v)
        den = m and (m[1] or tops.get(f.key) or 0)
        return f'<span class=meas><i style="width:{100 * m[0] / den:.0f}%"></i></span>' if den else ""

    o = [f'<ol class="options lensgrid{" stacked" if lens_grid_stacks(lens) else ""}">']
    for n, text in enumerate(opts, 1):
        o.append(f'<li class="option lensopt{" chosen" if is_chosen(n, text) else ""}">'
                 f'<div class=lhead>{esc(text)}{mark(n, text)}</div>')
        m = (mocks or {}).get(getattr(text, "lens", None), "")
        for i, f in enumerate(keys):
            v = getattr(text, f.key, "")
            tail = m if mocks and not own_row and i == len(keys) - 1 else ""
            o.append(f'<div class="cell f-{f.key}"><span class=fl>{esc(f.label)}:</span> {bar(f, v)}{esc(v)}{tail}</div>'
                     if v else f'<div class="cell f-{f.key}"><span class=fl>{esc(f.label)}:</span> '
                               f'<span class=muted>not estimated</span>{tail}</div>' if f.key == "size"
                     else f'<div class="cell f-{f.key}">{tail}</div>')
        if mocks and own_row:
            o.append(f'<div class="cell f-mock">{m}</div>')
        o.append("</li>")
    o.append("</ol>")
    return "".join(o)


def by_task(rows):
    out = {}
    for r in rows:
        if r.get("task"):
            out.setdefault(r["task"], []).append(r)
    return out


def current_dispatch(rows):
    """A task's rows since its latest first-round `dispatched`: the dispatch now running."""
    for i in range(len(rows) - 1, -1, -1):
        if rows[i].get("event") == "dispatched" and not rows[i].get("round"):
            return rows[i:]
    return []


def live(tasks, rows):
    """One dict per `doing` task: since_ts (when its current worker or round started), round,
    spent (limits.text() of its finished calls in this dispatch), tokens (its newest
    transcript so far, or None), last (the latest journal event). rows: the whole history."""
    mine = by_task(rows)
    per = _limits.rates(rows)
    out = []
    for t in sorted((t for t in tasks.values() if t["status"] == "doing"), key=lambda t: _tasks.id_key(t["id"])):
        trail = mine.get(t["id"], [])
        cur = current_dispatch(trail)
        starts = [r for r in cur if r.get("event") in ("dispatched", "resumed")]
        if not starts:  # moved to doing by hand
            starts = [r for r in trail if r.get("event") == "status" and r.get("to") == "doing"][-1:]
        since = parse_at(starts[-1].get("at")) if starts else None
        rnd = max([int(r.get("round") or 1) for r in cur if isinstance(r.get("round") or 1, int)] or [1])
        spent = _limits.text(_limits.use(cur, per))
        tokens = None
        if cur:
            last_start = starts[-1] if starts else {}
            session = last_start.get("session") if last_start.get("event") == "resumed" else None
            session = session or newest_session(worktree_of(trail, t["id"]), since)
            s = summary(session, worktree_of(trail, t["id"])) if session else None
            if s:
                tokens = sum(s["tokens"].get(k, 0) for k in ("input", "output", "cache_read", "cache_write"))
        steps = [r for r in (cur or trail) if r.get("event") != "window_call"]  # a call's window readings (T-820)
        last = steps[-1] if steps else None
        out.append({"id": t["id"], "title": t.get("title", ""), "tier": t.get("tier", ""),
                    "epic": t.get("epic") or None, "since_ts": since, "round": rnd, "spent": spent,
                    "tokens": tokens,
                    "last": (last["event"] + (f" {last['verdict']}" if last.get("verdict") else "")) if last else None})
    return out


# ---------- markdown, the safe subset ----------

def inline(text, tasks):
    """One line of untrusted text: escaped, then `code`, **bold** and task links."""
    out = []
    for i, part in enumerate(re.split(r"(`[^`\n]+`)", text)):
        if i % 2:
            out.append(f"<code>{esc(part[1:-1])}</code>")
        else:
            s = esc(part)
            s = re.sub(r"\*\*(?=\S)(.+?)(?<=\S)\*\*", r"<strong>\1</strong>", s)
            out.append(link_ids(s, tasks))
    return "".join(out)


def markdown(text, tasks):
    """The brief as HTML: headings, bullet and numbered lists, fenced code, paragraphs. Every
    character of the input is escaped first; no tag, attribute or URL from it survives."""
    out, para, items, kind, code = [], [], [], None, None

    def flush():
        nonlocal para, items, kind
        if para:
            out.append("<p>" + "<br>".join(inline(l, tasks) for l in para) + "</p>")
        if items:
            out.append(f"<{kind}>" + "".join(f"<li>{inline(i, tasks)}</li>" for i in items) + f"</{kind}>")
        para, items, kind = [], [], None

    for line in text.splitlines():
        if code is not None:
            if line.strip().startswith("```"):
                out.append("<pre><code>" + esc("\n".join(code)) + "</code></pre>")
                code = None
            else:
                code.append(line)
            continue
        if line.strip().startswith("```"):
            flush()
            code = []
            continue
        h = re.match(r"(#{1,6})\s+(.*)", line)
        b = re.match(r"\s*[-*+]\s+(.*)", line)
        n = re.match(r"\s*\d+[.)]\s+(.*)", line)
        if h:
            flush()
            lvl = min(len(h[1]) + 1, 6)
            out.append(f"<h{lvl}>{inline(h[2], tasks)}</h{lvl}>")
        elif b or n:
            want = "ul" if b else "ol"
            if para or (kind and kind != want):
                flush()
            kind = want
            items.append((b or n)[1])
        elif not line.strip():
            flush()
        elif items and line[:1].isspace():
            items[-1] += " " + line.strip()
        else:
            if items:
                flush()
            para.append(line)
    if code is not None:
        out.append("<pre><code>" + esc("\n".join(code)) + "</code></pre>")
    flush()
    return "\n".join(out)


# ---------- pages ----------

def asset(name):
    return (_config.PKG / name).read_text()


def page(title, body, nonce, script=False):
    """script: False, True (serve.js, the board's live table) or a tuple of asset names, one
    <script> each. The project's name ends every title, so tabs of several boards can be told apart."""
    names = ("serve.js",) if script is True else script or ()
    js = "".join(f'<script nonce="{nonce}">{asset(n)}</script>' for n in names)
    return ("<!doctype html><html lang=en><head><meta charset=utf-8>"
            '<meta name=viewport content="width=device-width, initial-scale=1">'
            '<meta name=color-scheme content="light dark">'
            f"<title>{esc(title)} · {esc(_config.HOME.name)}</title><style nonce=\"{nonce}\">{asset('serve.css')}</style></head>"
            f"<body><main>{body}</main>{js}</body></html>")


def bar(done, total):
    """A progress bar as SVG: its sizes are attributes, which the CSP allows, unlike a style."""
    w = round(90 * done / total) if total else 0
    return (f'<svg class=bar width=90 height=8 viewBox="0 0 90 8" aria-hidden=true><rect class=bg width=90 height=8 rx=4 />'
            f'<rect class=fg width={w} height=8 rx=4 /></svg>')


def park_mark(t):
    """`limited until HH:MM` / `asking` for a task dispatch parked, else ""."""
    lim = _tasks.limited(t)
    if lim:
        return f"limited until {_limits.clock(lim[0])}"
    return "asking" if _tasks.is_asking(t) else ""


def task_li(t, tasks, extra=""):
    flags = []
    if park_mark(t):
        flags.append(f'<span class=park>{esc(park_mark(t))}</span>')
    if t.get("epic"):
        flags.append(f'<a href="/e/{esc(t["epic"])}">{esc(t["epic"])}</a>')
    if who := _tasks.held_elsewhere(t):
        flags.append(f"held on {esc(who)}")
    if t["status"] == "ready" and not _tasks.deps_done(t, tasks):
        waits = [d for d in t.get("depends") or [] if tasks.get(d, {}).get("status") != "done"]
        if waits:
            flags.append("waits on " + link_ids(esc(",".join(waits)), tasks))
        else:  # every dependency is done, but this clone lacks its code (T-887, code_holds)
            flags.append("waits on " + ", ".join(link_ids(esc(d), tasks) + "'s code"
                                                  for d, _ in _tasks.code_holds(t, tasks)))
    tail = f' <span class=flags>({"; ".join(flags)})</span>' if flags else ""
    sc = prio_score(t, tasks)
    if sc is not None:
        n = _priority.unblocks(t, tasks)
        cod = f"cod {_priority.cod(t):g}" if t.get("cod") not in (None, "") else "not graded"
        why = str(t.get("cod_why") or "").strip()
        tail += (f' <span class="score" title="{esc(why or cod)}">p {sc:.0f}</span>'
                 f' <span class=flags>{esc(cod)}</span>'
                 + (f' <span class=flags>unblocks {n}</span>' if n > 0 else ""))
    return (f'<li><a class=id href="/t/{esc(t["id"])}">{esc(t["id"])}</a>'
            f'<span class=tier>{esc(t.get("tier"))}</span>{cat_span(t)}<span class=title>{esc(t.get("title"))}{tail}{extra}</span></li>')


def live_rows(rows, now):
    out = []
    for r in rows:
        el = secs(now - r["since_ts"]) if r["since_ts"] else "—"
        tok = "—" if r["tokens"] is None else format(r["tokens"], ",")
        out.append(f'<tr><td class=id><a href="/t/{esc(r["id"])}">{esc(r["id"])}</a></td><td>{esc(r["tier"])}</td>'
                   f'<td class=num>{esc(el)}</td><td class=num>{r["round"]}</td><td class=num>{esc(r["spent"])}</td>'
                   f'<td class="num hide-narrow">{tok}</td>'
                   f'<td class=hide-narrow>{esc(r["last"] or "—")}</td><td class=why>{esc(r["title"])}</td></tr>')
    return "".join(out)


def blocked_parts(t, tasks, rows):
    """A blocked task's diagnosis and the step filed for it (tasks.blocked_view, T-338), as
    escaped HTML lines: the agent's text is model output, escaped like task text."""
    v = _tasks.blocked_view(t, tasks, rows)
    if v["diagnosis"] is not None:
        out = [f"diagnosis: {link_ids(esc(v['diagnosis']), tasks)}", f"next: {link_ids(esc(v['step']), tasks)}"]
    else:
        out = [esc(v["pending"]) + (f" (log {log_link(v['log'])})" if v["log"] else "")]
    return out + [f"act: <code>{esc(v['act'])}</code>"]


def retried(tasks, rows):
    """T-389: (task, question id) for each task tasks.retry_waits says a diagnosis's retry left
    waiting on the human task its block filed, by id. The board and `ergon review` must agree, so
    this is only a cheap pre-filter (ready, with a proposed human dependency) before that rule."""
    maybe = [t for t in tasks.values() if t["status"] == "ready" and any(
        tasks.get(d, {}).get("tier") == "human" and tasks[d]["status"] == "proposed" for d in t.get("depends") or [])]
    return sorted(((t, h) for t in maybe if (h := _tasks.retry_waits(t, tasks, rows))), key=lambda x: _tasks.id_key(x[0]["id"]))


def retry_parts(t, hid, tasks):
    """The question a retried task waits on and the act that releases it, as escaped HTML lines
    (the question's title is task text), the question linked."""
    q = tasks.get(hid) or {}
    return [f'question <a href="/t/{esc(hid)}">{esc(hid)}</a>: {esc(q.get("title"))}',
            f"act: <code>{esc(f'ergon reject {hid} --reason R')}</code> (drops the question; "
            f"{esc(t['id'])} runs at the next dispatch) or <code>{esc(f'ergon approve {hid}')}</code>, "
            "do it, then close it"]


def dispatch_block(v):
    """The board's Dispatch section from tasks.dispatch_view() `v` (T-331): the state line, the use
    and what's left, the start command when it isn't running, and the use by kind in the period.
    The ids are what serve.js refreshes from /live.json; every value is escaped (a crash's `why` is
    an exception's text)."""
    auto = set(_tasks.AUTO_KINDS)
    kinds = "".join(f'<tr><td>{esc(k)}</td><td>{"automatic" if k in auto else "worker"}</td>'
                    f'<td class=num>{esc(x)}</td></tr>' for k, x in v["kinds"].items())
    start = v["start"] or ""
    return (f'<h2 id=dispatch>Dispatch</h2><p><b id=dispatch-line>{esc(v["line"])}</b></p>'
            f'<p id=dispatch-spend class=muted{"" if v["spend_line"] else " hidden"}>{esc(v["spend_line"] or "")}</p>'
            f'<p id=dispatch-start{"" if start else " hidden"}>start it from your own terminal: '
            f'<code id=dispatch-cmd>{esc(start)}</code></p>'
            f'<div class=table><table><thead><tr><th>kind</th><th>step</th><th>used in '
            f'<span id=dispatch-period>{esc(v["period"])}</span></th></tr></thead>'
            f'<tbody id=dispatch-kinds>{kinds}</tbody></table></div>')


def label_filter(tasks, query):
    """(want, keep, parts) for the board's `?label=facet:value` filter (T-692). `keep(t)` is true for
    every task when no label is asked. Invariant: a label that no task carries keeps nothing. `parts`
    is the board's label links and the filter note, every value escaped."""
    want = (urllib.parse.parse_qs(query).get("label") or [""])[0]
    cmap = _concepts.read_map()[0] if _config.CONCEPTS else {}
    facets = cmap.get("facets") or {}
    if not want:
        keep = lambda t: True  # noqa: E731
    else:
        facet, _, val = want.partition(":")
        keep = lambda t: val in _concepts.labels_of(t, cmap).get(facet, ()) if cmap else False  # noqa: E731
    parts = []
    if facets:
        links = " · ".join(
            f'{esc(f)}: ' + " ".join(
                f'<a href="/?label={urllib.parse.quote(f"{f}:{v}")}">{esc(v)}</a>' for v in d["values"])
            for f, d in facets.items())
        parts.append(f'<p class=labels>labels: {links}</p>')
    if want:
        note = "" if any(keep(t) for t in tasks.values()) else " No task has this label."
        parts.append(f'<p class=labels>label filter: <code>{esc(want)}</code> '
                     f'<a href="/">clear</a>{note}</p>')
    return keep, parts


def board_page(nonce, query=""):
    tasks, epics = _tasks.load(_config.ITEMS), _tasks.load(_config.EPICS)
    keep, label_parts = label_filter(tasks, query)
    rows = _history.read()
    trails = by_task(rows)
    c = counts(tasks)
    now = time.time()
    lv = [x for x in live(tasks, rows) if keep(tasks[x["id"]])]  # T-727: the label limits Live too
    b = [f'<div class=top><h1>{esc(_config.HOME.name)}</h1><span class=crumb>ergon board · read-only · <a href="/metrics">metrics</a></span></div>']
    b.append("<div class=counts>")
    for key, label, anchor in (("approval", "awaiting approval", "#proposed"),
                               ("choice", "awaiting choice", "#choice"),
                               ("acceptance", "awaiting acceptance", "#review"),
                               ("answer", "awaiting answer", "#answer")):
        b.append(f'<a class="count{" hot" if c[key] else ""}" href="{anchor}"><b id="count-{key}">{c[key]}</b>{label}</a>')
    b.append("</div>")
    b.extend(f"<p class=muted>{esc(text)}</p>" for text in _shared.sync_lines())
    b.extend(label_parts)
    b.append('<h2>Live <span id=live-at class=muted></span></h2>'
             f'<p id=live-empty{" hidden" if lv else ""}>no task is doing</p>'
             f'<div class=table><table id=live-table{"" if lv else " hidden"}><thead><tr><th>task</th><th>tier</th>'
             '<th>elapsed</th><th>round</th><th>used</th><th class=hide-narrow>tokens</th>'
             '<th class=hide-narrow>last</th><th>title</th></tr></thead>'
             f'<tbody id=live-body>{live_rows(lv, now)}</tbody></table></div>')
    b.append(dispatch_block(_tasks.dispatch_view(now, rows)))
    open_ = [t for t in tasks.values() if t["status"] not in ("done", "dropped") and keep(t)]
    waiting = sorted((t for t in open_ if t["status"] in ("proposed", "ready", "blocked")
                      and prio_score(t, tasks) is not None), key=lambda t: prio_key(t, tasks))
    if waiting:
        top = waiting[:PRIORITY_TOP]
        b.append(f'<h2 id=priority>Priority (top {len(top)} of {len(waiting)} not started)</h2>'
                 + priority_table(top, tasks) + grade_line())
    b.append(f'<h2 id=reviews>Reviews</h2>{reviews_table([r for r in rows if r.get("event") != "review" or keep(tasks.get(r.get("task")) or {})], tasks)}')
    for status in _tasks.TASK_STATUSES:
        group = sorted((t for t in open_ if t["status"] == status), key=lambda t: prio_key(t, tasks))
        if not group:
            continue
        more = ' <a class=more href="/review">review them →</a>' if status == "proposed" else ""
        b.append(f'<h2 id="{status}">{esc(status.upper())} ({len(group)}){more}</h2>')
        # PROPOSED has one list per epic, under a heading, even with no epic anywhere. A person approves
        # one epic's plan at a time. The h2 stays single: the counts bar links to #proposed.
        for k, ts in by_epic(group) if status == "proposed" else [(None, group)]:
            if status == "proposed":
                b.append(epic_head("mhead", "proposed", k, len(ts), epics))
            b.append("<ul class=tasks>")
            b.extend(task_li(t, tasks, last_review(trails.get(t["id"], [])) if status == "review" else
                             f'<span class=flags><br>{"<br>".join(blocked_parts(t, tasks, rows))}</span>'
                             if _tasks.is_blocked(t) else "")
                     for t in ts)
            b.append("</ul>")
    waits = [w for w in retried(tasks, rows) if keep(w[0])]
    if waits:
        b.append(f'<h2 id=retried>Retried, waiting on its question ({len(waits)})</h2><ul class=tasks>')
        b.extend(task_li(t, tasks, f'<span class=flags><br>{"<br>".join(retry_parts(t, hid, tasks))}</span>')
                 for t, hid in waits)
        b.append("</ul>")
    parents = [(t, _tasks.follow_ups(t, tasks)) for t in sorted(tasks.values(), key=lambda t: _tasks.id_key(t["id"]))
               if t["status"] == "done" and keep(t)]
    parents = [(t, f) for t, f in parents if f]
    if parents:
        b.append(f'<h2 id=followups>Done, follow-ups open ({len(parents)})</h2><ul class=tasks>')
        b.extend(task_li(t, tasks, f' <span class=flags>{esc(_tasks.status_text(t, tasks))}</span>') for t, _ in parents)
        b.append("</ul>")
    chose = [t for t in choices(tasks) if keep(t)]
    if chose:
        b.append(f'<h2 id=choice>Awaiting choice ({len(chose)})</h2><ul class=tasks>')
        b.extend(task_li(t, tasks, ' <span class=flags>options, no choice yet</span>') for t in chose)
        b.append("</ul>")
    asked = [t for t in asks(tasks) if keep(t)]
    if asked:
        b.append(f'<h2 id=answer>Awaiting answer ({len(asked)})</h2><ul class=tasks>')
        for t in asked:
            qs = "".join(f"<br>Q{n} {esc(q)}" + (f' <span class=muted>[{esc(" | ".join(o))}]</span>' if o else "")
                         for n, (q, o) in enumerate(_questions.asked(t)[0], 1))
            b.append(task_li(t, tasks, f"<span class=flags>{qs}</span>" if qs else ""))
        b.append("</ul>")
    if epics:
        b.append('<h2>Epics</h2><div class=table><table><thead><tr><th>epic</th><th>status</th><th>progress</th>'
                 '<th class=hide-narrow>proposed</th><th>title</th></tr></thead><tbody>')
        # Done and dropped epics stay reachable on their own /e/E-NNN page; the index lists only live ones.
        for e in (e for e in epics.values() if e.get("status") not in ("done", "dropped")):
            kids = [t for t in tasks.values() if t.get("epic") == e["id"] and t["status"] != "dropped"]
            done = sum(t["status"] == "done" for t in kids)
            pending = sum(t["status"] == "proposed" for t in kids)
            note = " <span class=flags>needs breakdown</span>" if not kids and e.get("status") == "open" else ""
            b.append(f'<tr><td class="mono id"><a href="/e/{esc(e["id"])}">{esc(e["id"])}</a></td><td>{esc(e.get("status"))}</td>'
                     f'<td class=num>{bar(done, len(kids))} {done}/{len(kids)}</td>'
                     f'<td class="num hide-narrow">{pending or ""}</td><td>{esc(e.get("title"))}{note}</td></tr>')
        b.append("</tbody></table></div>")
    by_tier = {tier: sum(t.get("tier") == tier for t in open_) for tier in _tasks.TIERS}
    b.append("<footer>open by tier: " + esc("  ".join(f"{k}:{v}" for k, v in by_tier.items())) + "</footer>")
    return page("ergon", "".join(b), nonce, script=True)


def journal_block(eid, tasks):
    """The epic's newest journal entry as HTML (model output: escaped like task text), with a
    muted line saying when, by which model and what share of the limits; or where to make one."""
    _, d = _gitops.latest_journal(eid)
    if not d:
        return f'<p class=muted>no journal entry yet: <code>ergon journal {esc(eid)}</code></p>'
    return (f'<div class=journal>{markdown(d["body"], tasks)}</div>'
            f'<p class=muted>journal generated {esc(d.get("generated"))} by {esc(d.get("model"))}'
            f' · {esc(estimated(d))}</p>')


def breakdown_block(eid, e=None):
    """The epic's breakdown runs (history `breakdown` rows): verdict, use, time, log link, and for a
    run that didn't file, its reason, the brief's empty sections (`asked`) and the agent's questions
    with their suggestions (T-288). With the epic e given and a run that asked, a line says whether
    the breakdown waits on the brief's empty sections or, answered, runs again by itself (T-289).
    '' if none."""
    every = _history.read()
    rows = [r for r in every if r.get("event") == "breakdown" and r.get("epic") == eid]
    if not rows:
        return ""
    owned, per = _limits.split(every)[2], _limits.rates(every)
    uses = {id(r): _limits.row_use(r, owned, per) for r in rows}

    def asking(r):
        out = ""
        if r.get("verdict") != "done" and r.get("reason"):
            out += f" · {esc(r['reason'])}"
        if isinstance(r.get("asked"), list) and r["asked"]:
            out += f'<br><span class=muted>empty in the brief:</span> {esc(", ".join(map(str, r["asked"])))}'
        qs = [q for q in r.get("questions") or [] if isinstance(q, dict) and q.get("text")]
        if qs:
            out += "<ul>" + "".join(
                f'<li>{esc(q["text"])}' + ("<ul>" + "".join(f"<li>{esc(o)}</li>" for o in q.get("options") or [])
                                          + "</ul>" if q.get("options") else "") + "</li>" for q in qs) + "</ul>"
        return out

    items = "".join(
        f'<li><span class="v-{esc(r.get("verdict"))}">{esc(r.get("verdict"))}</span> · {esc(_limits.text(uses[id(r)]))} · '
        f'{esc(secs(r.get("seconds")))} · <span class=muted>{esc(r.get("at"))}</span>'
        + (f' · log {log_link(r["log"])}' if r.get("log") else "") + asking(r) + "</li>" for r in rows)
    state = ""
    if e and any(r.get("asked") for r in rows):
        empty = _tasks.empty_answers(e)
        if empty:
            state = f"<p>waiting on {esc(' / '.join(empty))}: fill {'it' if len(empty) == 1 else 'them'} in the brief</p>"
        elif _breakdown.breakdown_candidates(_tasks.load(_config.ITEMS), {eid: e}, _gitops.approvals()):
            state = "<p>answered: dispatch breaks it down again on its next scan</p>"
    return f"<h2>Breakdown runs</h2><p>{len(rows)} run(s), {esc(_limits.text(_limits.add(*uses.values())))}</p>{state}<ul>{items}</ul>"


def epic_dep_map(eid, tasks):
    """The epic's open tasks (not done, not dropped) on dep_map, each box with the components it
    changes when the concept map loads; boxes link to /t/T-NNN. A muted line when none is open."""
    open_ = sorted((t for t in tasks.values() if t.get("epic") == eid and t["status"] not in ("done", "dropped")),
                   key=lambda t: _tasks.id_key(t["id"]))
    if not open_:
        return "<h2>Dependency map</h2><p class=muted>no open task in this epic</p>"
    cmap = review_map()[0]
    return (f'<h2>Dependency map</h2><div class=mapwrap>'
            f'{dep_map(open_, tasks, {}, f"the open tasks of {eid}", cmap, anchor=False)}</div>'
            '<p class=legend>The open tasks. An arrow points from a dependency to the task that waits on it; '
            'a done or outside dependency is drawn too.' + (" A box's third line names the concept-map "
                                                            "components its touches fall in." if cmap else "") + "</p>")


def epic_file_block(e, tasks):
    """Status line, Frontmatter table and Brief of EPIC.md, as task_page renders a task file.
    Invariant: every value goes through esc() (link_ids/markdown escape first), so nothing raw survives."""
    st = str(e.get("status") or "")
    out = [f'<p><span class="status st-{esc(st)}">{esc(st)}</span></p>',
           "<h2>Frontmatter</h2><div class=table><table><tbody>"]
    for k in (k for k in e if not k.startswith("_")):
        v = e[k]
        v = ", ".join(v) if isinstance(v, list) else str(v)
        out.append(f"<tr><th>{esc(k)}</th><td class=why>{link_ids(esc(v), tasks)}</td></tr>")
    out.append("</tbody></table></div>")
    out.append(f'<h2>Brief</h2><div class=brief>{markdown(e.get("_body") or "", tasks)}</div>')
    return "".join(out)


def epic_tasks(eid, tasks):
    """Every task whose epic: is eid, except dropped ones, by OPEN_STATUSES, then done, then ID.
    Invariant: each row's id is `row-<task ID>`, because the card of a proposed task (epic_proposed)
    keeps the plain task ID that its links point to, and an id occurs once on a page."""
    order = OPEN_STATUSES + ("done",)
    mine = sorted((t for t in tasks.values() if t.get("epic") == eid and t["status"] != "dropped"),
                  key=lambda t: (order.index(t["status"]) if t["status"] in order else len(order),
                                 _tasks.id_key(t["id"])))
    if not mine:
        return "<h2>Tasks</h2><p class=muted>no task in this epic</p>"
    rows = []
    for t in mine:
        tid, st = esc(t["id"]), esc(t["status"])
        deps = ", ".join(link_ids(esc(d), tasks) for d in t.get("depends") or [])
        rows.append(f'<tr id="row-{tid}"><td class="mono id"><a href="/t/{tid}">{tid}</a></td>'
                    f'<td class=why>{esc(t.get("title"))}</td><td><span class="status st-{st}">{st}</span></td>'
                    f'<td>{esc(t.get("tier"))}</td><td class=why>{deps}</td></tr>')
    return ('<h2>Tasks</h2><div class=table><table><thead><tr><th>ID</th><th>title</th><th>status</th>'
            f'<th>tier</th><th>depends</th></tr></thead><tbody>{"".join(rows)}</tbody></table></div>')


def epic_quiz(eid, tasks):
    """The current quiz questions on eid's proposed tasks, scored by serve.js like /review's."""
    name, data = latest_quiz()
    if data is None:
        return "<h2>Quiz</h2><p class=muted>No quiz yet. Run <code>ergon quiz</code>.</p>"
    qs = [q for q in current_questions(data, tasks)[0] if tasks[q["task"]].get("epic") == eid]
    if not qs:
        return "<h2>Quiz</h2><p class=muted>No current question on this epic. Run <code>ergon quiz</code>.</p>"
    return "<h2>Quiz</h2>" + quiz_block(qs, lambda tid: f"/t/{tid}")


def epic_page(eid, nonce, now=None):
    epics = _tasks.load(_config.EPICS)
    e = epics.get(eid)
    if not e:
        return None
    tasks = _tasks.load(_config.ITEMS)
    rows = _history.read()
    trails = by_task(rows)

    def tokens(r):
        s = summary(r.get("session"), worktree_of(trails.get(r.get("task"), []), r.get("task")))
        return sum(s["tokens"].get(k, 0) for k in ("input", "output", "cache_read", "cache_write")) if s else None

    # A history row names its epic itself, so drop a dropped task's rows: filtering tasks is not enough.
    kept = [r for r in rows if tasks.get(r.get("task"), {}).get("status") != "dropped"]
    owned, per = _limits.split(rows)[2], _limits.rates(rows)
    tl = _timeline.build(kept, tasks, eid, now or time.time(), tokens, lambda r: _limits.row_use(r, owned, per))
    used = _limits.use([r for r in kept if r.get("epic") == eid or tasks.get(r.get("task"), {}).get("epic") == eid], per)
    b = [f'<div class=top><a href="/">← board</a><span class=crumb>{esc(_config.HOME.name)}</span></div>',
         f'<h1>{esc(eid)} {esc(e.get("title"))}</h1>', epic_file_block(e, tasks), epic_tasks(eid, tasks),
         epic_proposed(eid, tasks), epic_quiz(eid, tasks), epic_dep_map(eid, tasks), f'<h2>Architecture</h2>{arch_block(eid, e, tasks)}']
    flow = diagram_block(dict(e, id=eid), tasks, page_open=True)
    if flow:
        b.append(f"<h2>Flow</h2>{flow}")
    scripts = ("serve.js", "epic.js")  # each does nothing on a page without its own elements
    jb = journal_block(eid, tasks) + breakdown_block(eid, e) + "<h2>Usage</h2>" + use_list(used)
    if not tl["lanes"]:
        b.append(jb)
        b.append("<p class=muted>no task of this epic has a journal yet</p>")
        return page(f"{eid} · {e.get('title', '')}", "".join(b), nonce, script=scripts)
    human, machine = _timeline.totals(tl)
    total = human + machine
    b.append(jb)
    b.append(f'<p>{len(tl["lanes"])} task(s) · {esc(secs(tl["t1"] - tl["t0"]))} end to end · {esc(_limits.text(used))} · '
             f'waiting on a human {esc(secs(human))}'
             + (f' ({round(100 * human / total)}% of lane time)' if total else "") + "</p>")
    b.append('<div class=player><button id=play type=button>▶ replay</button>'
             '<label>speed <select id=speed><option value=1>×1<option value=2>×2<option value=4>×4'
             '<option value=8>×8<option value=16>×16</select></label>'
             '<input id=scrub type=range min=0 max=1000 value=1000 aria-label="position">'
             '<span id=clock class=muted></span></div>'
             '<div class=muted>×1 plays the whole epic in a minute.</div>')
    b.append(f'<div class=tlwrap>{_timeline.svg(tl)}</div><div id=tip class=tip hidden></div>')
    b.append('<p class=legend><span class="sw k-worker"></span>worker <span class="sw k-verify"></span>verify '
             '<span class="sw k-review"></span>review <span class="sw o-fail"></span>failed '
             '<span class="sw o-ok"></span>passed / landed <span class="sw human"></span>waiting on a human '
             '(approval, answer, accept, blocked) <span class="sw k-queued"></span>queued</p>')
    return page(f"{eid} · {e.get('title', '')}", "".join(b), nonce, script=scripts)


def run_card(label, r, where, tasks, use=None):
    """One run: tier, verdict, use (limits.text()), time, reason, log, transcript usage, resume command."""
    v = str(r.get("verdict") or "")
    shown = f'<span>{esc(use)}</span>' if use else ""
    head = (f'<div class=head><b>{esc(label)}</b><span class=tier>{esc(r.get("tier") or "?")}</span>'
            f'<span class="v-{esc(v)}">{esc(v)}</span>{shown}'
            f'<span>{esc(secs(r.get("seconds")))}</span><span class=muted>{esc(r.get("at"))}</span></div>')
    body = ""
    if r.get("reason"):
        body += f'<div class=why>{link_ids(esc(r["reason"]), tasks)}</div>'
    if r.get("log"):
        body += f"<div>log {log_link(r['log'])}</div>"
    sid = r.get("session")
    if r.get("cli") == "codex":
        if sid:
            body += f'<div>Codex session {esc(sid)}</div>'
        body += "<pre>" + esc("\n".join(_runner.codex_run_usage(where, r))) + "</pre>"
    elif sid:
        s = summary(sid, where)
        if s:
            body += "<ul>" + "".join(f"<li>{esc(l)}</li>" for l in _transcripts.describe(s)) + "</ul>"
        else:
            body += "<div class=muted>transcript not found</div>"
        cmd = f"cd {shlex.quote(str(where))} && claude --resume {shlex.quote(str(sid))}"
        gone = "" if Path(where).is_dir() else " <span class=muted>(worktree since removed)</span>"
        body += f"<code class=cmd>{esc(cmd)}</code>{gone}"
    return f"<div class=run>{head}{body}</div>"


def unjournaled(tid, trail, tier=None):
    """Runs of tid whose <state>/runs/<ID>-<time>[-suffix].json log no journal row names: runs
    from before the history existed. Read from the log itself: verdict, cost, session."""
    named = {Path(str(r["log"])).name for r in trail if r.get("log")}
    out = []
    for p in sorted(_config.RUNS.glob(f"{tid}-*.json")):
        m = _report.RUN_LOG.match(p.name)
        if not m or m["id"] != tid or p.name in named:
            continue
        kind = (p.stem.rsplit("-", 1)[1] if re.search(r"-(review\d*|fix\d+)$", p.stem) else "worker")
        try:
            d = json.loads(p.read_text(errors="replace"))
        except (OSError, ValueError):
            d = None
        if not isinstance(d, dict):
            d = {}
        text = str(d.get("result") or "")
        if kind.startswith("review"):
            last = next((l for l in reversed(text.strip().splitlines()) if l.strip()), "")
            got = re.match(r"^\W*REVIEW:\s*(pass|fail)\b", last.strip(" *`"))
            verdict = got[1] if got and not d.get("is_error") else "fail"
        else:
            got = re.findall(r"^\W*RESULT:\s*(done|blocked)\b", text, re.M)
            verdict = got[-1] if got and not d.get("is_error") else "blocked"
        suffix = _config.difficulty(p.stem.rsplit("-", 1)[1])
        out.append({"kind": kind, "verdict": verdict, "cost": d.get("total_cost_usd"),
                    "tier": suffix if suffix in _config.WORKER_TIERS else None if kind.startswith("review") else tier,
                    "session": d.get("session_id") if not kind.startswith("review") else None,
                    "at": f"{m['date']}-{m['m']}-{m['d']}", "log": p.relative_to(_config.HOME).as_posix()})
    return out


IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
               ".webp": "image/webp"}  # not .svg: it can carry script


def evidence_section(tid, trail):
    """The worker's evidence from the latest `evidence` row: images inline, other files linked
    through /runs/; every caption and name escaped. '' when there is none."""
    rows = [r for r in trail if r.get("event") == "evidence"]
    if not rows:
        return ""
    files, refused = rows[-1].get("files") or [], rows[-1].get("refused") or []
    d = _config.RUNS / f"{tid}-evidence"
    out = []
    for f in files:
        name = str(f.get("name") or "") if isinstance(f, dict) else ""
        if not name or not (d / name).is_file() or not EV_NAME.fullmatch(name):
            continue
        href = f"/runs/{urllib.parse.quote(d.name)}/{urllib.parse.quote(name)}"
        cap = esc(f.get("caption") or "(no caption)")
        if Path(name).suffix.lower() in IMAGE_TYPES:
            out.append(f'<figure><a href="{href}"><img src="{href}" alt="{cap}" style="max-width:100%"></a>'
                       f"<figcaption>{cap}</figcaption></figure>")
        else:
            out.append(f'<p><a href="{href}">{esc(name)}</a> · {cap}</p>')
    out += [f'<p class=muted>refused: {esc(r)}</p>' for r in refused]
    return "<h2>Evidence</h2>" + "".join(out) if out else ""


def decisions_section(trail):
    """Each worker run's DECIDED lines, from its `decided` history rows (one per run that made
    choices, `round` absent on round 1): what, why and evidence, all escaped. '' when there are none."""
    out = []
    for r in trail:
        if r.get("event") != "decided":
            continue
        items = [d for d in r.get("decisions") or [] if isinstance(d, dict) and d.get("what")]
        if not items:
            continue
        out.append(f'<p class=muted>round {esc(r.get("round") or 1)}</p><ul>' + "".join(
            f'<li>{esc(d["what"])}' + (f' — {esc(d.get("why"))}' if d.get("why") else "")
            + (f' <span class=muted>({esc(d.get("evidence"))})</span>' if d.get("evidence") else "") + "</li>"
            for d in items) + "</ul>")
    return "<h2>Decisions</h2>" + "".join(out) if out else ""


def related_block(t, tasks):
    """The task page's Related section (concepts.links), as HTML parts: nothing without a
    `concepts` key, a note when the map doesn't load or the task has no tags."""
    if not _config.CONCEPTS:
        return []
    cmap, errs = _concepts.read_map()
    b = ["<h2>Related</h2>"]
    if errs:
        return b + [f'<p class=muted>the concept map does not load ({esc(errs[0])}); `ergon check` lists why</p>']
    ls = _concepts.links(t, tasks, cmap)
    note = _concepts.stamp_note(t, cmap)
    if not ls["components"]:
        return b + [f'<p class=muted>no concepts: run <code>ergon tag {esc(t["id"])}</code></p>']
    b.append(f'<p>concepts: <code>{esc(", ".join(ls["components"]))}</code>'
             + (f' <span class=muted>(stale: {esc(note)})</span>' if note else "") + "</p>")

    def li(o, extra):
        return (f'<li><a class=id href="/t/{esc(o["id"])}">{esc(o["id"])}</a>'
                f'<span class="status st-{esc(o.get("status"))}">{esc(o.get("status"))}</span>'
                f'<span class=title>{esc(o.get("title"))} <span class=flags>{esc(extra)}</span></span></li>')

    for head, rows in (("Open, sharing a component", [li(o, ", ".join(c)) for o, c in ls["sharing"]]),
                       ("Open, sharing only a concern", [li(o, ", ".join(c)) for o, c in ls["concern"]]),
                       ("Builds on (done, by component overlap)",
                        [li(o, f"{j:.2f}: " + ", ".join(c)) for o, j, c in ls["builds_on"]])):
        b.append(f'<p class=muted>{esc(head)}</p>')
        b.append('<ul class=tasks>' + "".join(rows) + "</ul>" if rows else "<p>none</p>")
    if ls["missing"]:
        b.append('<p class=muted>Missing depends</p><ul class=tasks>')
        for c, intro in ls["missing"]:
            o = tasks[intro]
            b.append(li(o, f"introduces {c}, which this task uses, but isn't in its depends:"))
        b.append("</ul>")
    return b


def task_page(tid, nonce):
    tasks = _tasks.load(_config.ITEMS)
    t = tasks.get(tid)
    if not t:
        return None
    rows = _history.read()
    trail = by_task(rows).get(tid, [])
    b = [f'<div class=top><a href="/">← board</a><span class=crumb>{esc(_config.HOME.name)}</span></div>',
         f'<h1>{esc(tid)} {esc(t.get("title"))}</h1>',
         f'<p><span class="status st-{esc(t["status"])}">{esc(t["status"])}</span> · '
         f'<span class=tier>{esc(t.get("tier"))}</span> <span class=tier>{esc(_tasks.category(t))}</span>'
         + (f' · <span class=park>{esc(park_mark(t))}</span>' if park_mark(t) else "")
         + (f' · <span class=flags>held on {esc(who)}</span>' if (who := _tasks.held_elsewhere(t)) else "") + '</p>']

    if _tasks.is_asking(t):
        b.append("<h2>Open questions</h2>")
        for n, (q, o) in enumerate(_questions.asked(t)[0], 1):
            b.append(f"<p>Q{n} {esc(q)}</p>")
            if o:
                b.append("<ul class=options>" + "".join(f"<li>{esc(x)}</li>" for x in o) + "</ul>")

    if _tasks.is_blocked(t):
        b.append("<h2>Blocked</h2>" + "".join(f"<p>{p}</p>" for p in blocked_parts(t, tasks, rows)))
    hid = _tasks.retry_waits(t, tasks, rows)
    if hid:
        b.append("<h2>Retried, waiting on its question</h2>"
                 + "".join(f"<p>{p}</p>" for p in retry_parts(t, hid, tasks)))

    fus = _tasks.follow_ups(t, tasks, open_only=False)
    if fus:
        b.append(f'<h2>Follow-ups</h2><p>{esc(_tasks.status_text(t, tasks))}</p><ul class=tasks>')
        for c in fus:
            b.append(f'<li><a class=id href="/t/{esc(c["id"])}">{esc(c["id"])}</a>'
                     f'<span class="status st-{esc(c["status"])}">{esc(c["status"])}</span>{cat_span(c)}'
                     f'<span class=title>{esc(c.get("title"))}</span></li>')
        b.append("</ul>")

    b += related_block(t, tasks)

    # priority
    sc = prio_score(t, tasks)
    if sc is not None:
        n = _priority.unblocks(t, tasks)
        size = _priority.SIZE[t.get("tier")]
        graded = str(t.get("graded") or "").strip()
        has_cod = t.get("cod") not in (None, "")
        parts = (f'cod {_priority.cod(t):g}' if has_cod else "not graded (neutral 50)")
        parts += f", unblocks {n}, size {size}"
        row_ = [f"<tr><th>score</th><td>{sc:.1f} <span class=muted>({esc(parts)})</span></td></tr>"]
        if t.get("cod_why"):
            row_.append(f'<tr><th>cod_why</th><td class=why>{link_ids(esc(str(t["cod_why"])), tasks)}</td></tr>')
        if graded:
            row_.append(f"<tr><th>graded</th><td>{esc(graded)}</td></tr>")
        b.append("<h2>Priority</h2><div class=table><table class=prio><tbody>" + "".join(row_) + "</tbody></table></div>")

    # frontmatter
    b.append("<h2>Frontmatter</h2><div class=table><table><tbody>")
    keys = _tasks.TASK_KEYS + [k for k in t if k not in _tasks.TASK_KEYS and not k.startswith("_")]
    for k in keys:
        v = t.get(k, "")
        v = ", ".join(v) if isinstance(v, list) else str(v)
        b.append(f"<tr><th>{esc(k)}</th><td class=why>{link_ids(esc(v), tasks)}</td></tr>")
    b.append("</tbody></table></div>")

    # the brief
    b.append(f'<h2>Brief</h2><div class=brief>{markdown(no_options(t["_body"]), tasks)}</div>')
    b.append(options_html(t, page_open=True))
    b.append(mock_block(t, page_open=True))
    flow = diagram_block(t, tasks, page_open=True)
    if flow:
        b.append(f"<h2>Flow</h2>{flow}")

    # totals, and the share of each provider's limits by model (T-821)
    owned, per = _limits.split(rows)[2], _limits.rates(rows)
    used = _limits.use(trail, per)
    reviews = [r for r in trail if _history.reviewer_row(r)]  # human-command rows are not reviewer verdicts
    runs =[r for r in trail if r.get("event") == "worker_end"]
    old = unjournaled(tid, trail, t.get("tier"))
    b.append(f"<h2>Usage</h2>{use_list(used)}")
    b.append(f"<h2>Runs</h2><p>{len(runs)} worker run(s), {len(reviews)} review(s), {esc(_limits.text(used))}"
             + (f'; last review <span class="v-{esc(reviews[-1].get("verdict"))}">{esc(reviews[-1].get("verdict"))}</span>'
                f' (round {esc(reviews[-1].get("round") or 1)})' if reviews else "")
             + (f"; {len(old)} older run log(s) the journal doesn't cover" if old else "") + "</p>")

    # each worker run, with its session
    wt = None
    for r in trail:
        if r.get("event") == "dispatched" and r.get("worktree"):
            wt = _config.HOME / str(r["worktree"])
        if r.get("event") == "worker_end":
            b.append(run_card(f"round {r.get('round') or 1}", r, wt or _config.WORKTREES / tid, tasks,
                              _limits.text(_limits.row_use(r, owned, per))))
    for r in old:  # a log from before the history: it has only its dollar cost
        b.append(run_card(r["kind"], r, _config.WORKTREES / tid, tasks,
                          _limits.text(_limits.estimate(r.get("cost"), "claude", r.get("model"), per))))

    if reviews:
        b.append('<h2>Reviews</h2><div class=table><table><thead><tr><th>round</th><th>verdict</th><th>reviewer</th>'
                 '<th>use</th><th class=hide-narrow>time</th><th>reason</th><th>log</th></tr></thead><tbody>')
        for r in reviews:
            v = str(r.get("verdict") or "")
            price = esc(_limits.text(_limits.row_use(r, owned, per)))
            b.append(f'<tr><td class=num>{esc(r.get("round") or 1)}</td><td class="v-{esc(v)}">{esc(v)}</td>'
                     f'<td>{esc(r.get("reviewer"))}</td><td class=num>{price}</td>'
                     f'<td class="num hide-narrow">{esc(secs(r.get("seconds")))}</td>'
                     f'<td class=why>{link_ids(esc(r.get("reason") or ""), tasks)}</td><td>{log_link(r.get("log"))}</td></tr>')
        b.append("</tbody></table></div>")

    if trail:
        b.append('<h2>Journal</h2><div class=table><table><thead><tr><th>at</th><th>event</th><th>round</th>'
                 '<th>detail</th></tr></thead><tbody>')
        skip = {"at", "task", "epic", "event", "round", "log", "cost"}  # T-821: the Usage section prints no dollars
        for r in trail:
            if r.get("event") == "window_call":
                if r.get("ended") is None:  # Each call has a start row and an end row.
                    continue
                detail = f"kind={r.get('kind', '')}; model={r.get('model', '')}; points={json.dumps(r.get('points', {}), ensure_ascii=False)}"
                b.append(f'<tr><td class="muted mono">{esc(r.get("at"))}</td><td>window_call</td>'
                         f'<td class=num>{esc(r.get("round") or "")}</td><td class=why>{esc(detail)}</td></tr>')
                continue
            detail = "; ".join(f"{k}={json.dumps(v, ensure_ascii=False) if not isinstance(v, str) else v}"
                               for k, v in r.items() if k not in skip and v not in (None, "", [], {}))
            log = f" · {log_link(r['log'])}" if r.get("log") else ""
            b.append(f'<tr><td class="muted mono">{esc(r.get("at"))}</td><td>{esc(r.get("event"))}</td>'
                     f'<td class=num>{esc(r.get("round") or "")}</td><td class=why>{link_ids(esc(detail), tasks)}{log}</td></tr>')
        b.append("</tbody></table></div>")

    b.append(decisions_section(trail))
    b.append(evidence_section(tid, trail))
    logs = sorted(p.name for p in _config.RUNS.glob(f"{tid}-*") if p.is_file() and LOG_NAME.fullmatch(p.name))
    if logs:
        b.append("<h2>Logs</h2><ul>" + "".join(
            f'<li><a href="/runs/{esc(urllib.parse.quote(n))}">{esc(n)}</a></li>' for n in logs) + "</ul>")
    return page(f"{tid} · {t.get('title', '')}", "".join(b), nonce)


# ---------- /review: what a human reads before `ergon approve` ----------
# Everything here is computed from files at request time. The quiz is the one part serve can't
# make (it would mean launching claude): `ergon quiz` writes it to <state>/runs/quiz/, and this
# page only reads the newest file, keeping the questions whose task is still proposed and whose
# brief hashes the same as when the question was written.

QUIZ_FILE = re.compile(r"quiz-\d{8}-\d{6}\.json")
MAP_W, MAP_H, MAP_GX, MAP_GY, MAP_PAD = 150, 36, 46, 12, 8


def quiz_dir():
    return _config.RUNS / "quiz"


def brief_hash(t):
    """A short hash of what a quiz question about t was written from: its title, tier, tier_why,
    depends, touches and body. Any edit to those makes its old questions stale."""
    parts = [t.get("title") or "", t.get("tier") or "", t.get("tier_why") or "",
             list(t.get("depends") or []), list(t.get("touches") or []), t.get("_body") or ""]
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()[:16]


def section(body, name):
    """The text under a `## name` heading of a brief, up to the next `##` heading; None if absent."""
    m = re.search(rf"^##[ \t]+{re.escape(name)}[ \t]*$(.*?)(?=^##[ \t]|\Z)", body, re.M | re.S | re.I)
    return m[1].strip("\n") if m else None


def no_options(body):
    """body without its `## Options` sections: options_html shows them, in lens order and unmarked."""
    return re.sub(r"^##[ \t]+Options[ \t]*$.*?(?=^##[ \t]|\Z)", "", body or "", flags=re.M | re.S | re.I)


def blank(text):
    return not re.sub(r"<!--.*?-->", "", text or "", flags=re.S).strip()


def in_checkout(rel):
    """Path rel inside the main checkout or a companion checkout, if it exists there and stays
    there once resolved; else None. Absolute paths and `..` escapes never resolve."""
    rel = str(rel).strip()
    if not rel or rel.startswith(("/", "~")) or "\\" in rel:
        return None
    roots = [_config.HOME] + [c["path"] for c in _config.COMPANIONS]
    for c in _config.COMPANIONS:  # `org/product/src/x.rs` or `.product/src/x.rs` names the companion's file
        for prefix in c["touches"]:
            if rel.startswith(prefix + "/"):
                roots.append((c["path"], rel[len(prefix) + 1:]))
    for root in roots:
        root, sub = root if isinstance(root, tuple) else (root, rel)
        base = Path(root).resolve()
        p = (base / sub).resolve()
        if (p == base or base in p.parents) and p.exists():
            return p
    return None


def findings(t, tasks):
    """What a reviewer should look at before approving t, from files only: citations and
    touches that don't exist, empty Done when / tier_why / touches, dead dependencies."""
    out = []
    body = t.get("_body") or ""
    seen = set()
    for m in _tasks.CITE.finditer(body):
        path, lo, hi = m[1], m[2], m[3]
        if not lo or "://" in body[max(0, m.start() - 8):m.end()] or (path, lo, hi) in seen:
            continue
        seen.add((path, lo, hi))
        if "/" not in path and not (_config.HOME / path).exists():
            continue  # a bare name may live anywhere; without git's index we can't tell
        p = in_checkout(path)
        if p is None:
            out.append(f"cites {path}:{lo}: no such file in the main checkout")
        elif p.is_file():
            try:
                with open(p, "rb") as f:
                    n = sum(chunk.count(b"\n") for chunk in iter(lambda: f.read(1 << 16), b"")) + 1
            except OSError:
                continue
            want = int(hi or lo)
            if want > n:
                out.append(f"cites {path}:{lo}{'-' + hi if hi else ''}: the file has {n} lines")
    every_touch = tuple(k for c in _config.COMPANIONS for k in c["touches"])
    touches = [str(p).strip() for p in t.get("touches") or [] if str(p).strip()]
    for p in touches:
        q = p.rstrip("/")
        if " " in q or not ("/" in q or _tasks.CITE_EXT.search(q)) or re.search(r"[*?\[]", q) \
                or q in every_touch or "://" in q:
            continue  # a host, a noun, a glob or a companion repo's name
        if in_checkout(q) is None:
            out.append(f"touches {p}: not in the main checkout (a new file, or a typo?)")
    if t.get("status") == "proposed" and t.get("cod") in (None, ""):
        out.append("not graded: no cod:, so it ranks at the neutral 50")
    if t.get("status") == "proposed" and _tasks.category(t) == "feature":
        if not _tasks.has_options(t):
            if not str(t.get(_tasks.SINGLE_KEY) or "").strip():  # T-349: `single:` files one variant, no choice
                out.append("a proposed feature with no ## Options: nothing offers the human a choice")
        elif _tasks.choice_problem(t):
            out.append("has ## Options and no choice yet: a human runs ergon choose first")
    if blank(section(body, "Done when")):
        out.append("Done when is empty: nothing says when the task is finished")
    if blank(t.get("tier_why")):
        out.append("tier_why is empty: nothing says why this tier")
    if not touches:
        out.append("touches is empty: nothing says what it changes")
    for d in t.get("depends") or []:
        s = tasks.get(d, {}).get("status")
        if s is None:
            out.append(f"depends on {d}: no such task")
        elif s == "dropped":
            out.append(f"depends on {d}, which was dropped: it can never clear")
        elif s == "proposed":
            out.append(f"depends on proposed {d}: approving this alone leaves it waiting.")
    return out


# A correct option is "far longer" when it passes the longest wrong one by both margins. The ratio
# leaves near-equal options alone. The character floor does the same for very short ones.
QUIZ_LONG_RATIO, QUIZ_LONG_CHARS = 1.5, 15


def valid_question(q):
    """A quiz question as `ergon quiz` writes it, or None if anything is off. That includes a
    correct option far longer than every wrong one, which a reader could guess by its length."""
    if not isinstance(q, dict):
        return None
    opts = q.get("options")
    ans = q.get("answer")
    if not (isinstance(q.get("task"), str) and TASK_ID.fullmatch(q["task"])
            and isinstance(q.get("question"), str) and q["question"].strip()
            and isinstance(opts, list) and 2 <= len(opts) <= 6
            and all(isinstance(o, str) and o.strip() for o in opts)
            and isinstance(ans, int) and not isinstance(ans, bool) and 0 <= ans < len(opts)):
        return None
    lengths = [len(o.strip()) for o in opts]
    right = lengths.pop(ans)
    wrong = max(lengths)
    if right > wrong * QUIZ_LONG_RATIO and right - wrong > QUIZ_LONG_CHARS:
        return None
    return {"task": q["task"], "hash": str(q.get("hash") or ""), "question": q["question"].strip(),
            "options": [o.strip() for o in opts], "answer": ans,
            "explanation": str(q.get("explanation") or "").strip()}


def latest_quiz():
    """(file name, its data) for the newest <state>/runs/quiz/quiz-<time>.json, or (None, None)."""
    try:
        names = sorted(n for n in os.listdir(quiz_dir()) if QUIZ_FILE.fullmatch(n))
    except OSError:
        return None, None
    for name in reversed(names):
        p = quiz_dir() / name
        try:
            if p.is_symlink() or not p.is_file():
                continue
            d = json.loads(p.read_text(errors="replace"))
        except (OSError, ValueError):
            continue
        if isinstance(d, dict):
            return name, d
    return None, None


def current_questions(quiz, tasks):
    """(questions still about a proposed task's current brief, how many were left out)."""
    raw = quiz.get("questions") if isinstance(quiz, dict) else None
    keep, stale = [], 0
    for q in raw if isinstance(raw, list) else []:
        q = valid_question(q)
        if q is None:
            continue
        t = tasks.get(q["task"])
        if t and t["status"] == "proposed" and q["hash"] == brief_hash(t):
            keep.append(q)
        else:
            stale += 1
    return keep, stale


# ---------- restatements: an agent's plain reading of each proposed brief (T-388) ----------
# `ergon restate` (cli.py) writes them; serve only reads. One file, <state>/runs/restate/restate.json:
# {"restatements": {<brief_hash>: {"task", "text", "model", "generated"}}}. Invariants: an entry is
# shown only for a proposed task whose current brief_hash is its key (so an edit hides it, and
# reverting the edit shows it again), its text never holds recommendation wording (cli refuses that
# before writing), and it is always escaped where shown, never read as markdown.

def restate_file():
    return _config.RUNS / "restate" / "restate.json"


def load_restatements():
    """{brief hash: entry} from restate_file(), {} if it's missing, a symlink or unreadable."""
    p = restate_file()
    try:
        if p.is_symlink() or not p.is_file():
            return {}
        d = json.loads(p.read_text(errors="replace"))
    except (OSError, ValueError):
        return {}
    r = d.get("restatements") if isinstance(d, dict) else None
    return {k: v for k, v in r.items() if isinstance(v, dict) and isinstance(v.get("text"), str)
            and isinstance(v.get("task"), str)} if isinstance(r, dict) else {}


def restatement(t, store=None):
    """The stored entry restating t's current brief, or None (none written, or the brief changed since)."""
    if t.get("status") != "proposed":
        return None
    e = (load_restatements() if store is None else store).get(brief_hash(t))
    return e if e and e["task"] == t["id"] and e["text"].strip() else None


def restate_lines(t, store=None, indent="         "):
    """The terminal lines `ergon review` (plain and interactive) prints under a brief; [] with no current one."""
    e = restatement(t, store)
    if not e:
        return []
    import textwrap
    who = f" ({e['model']})" if isinstance(e.get("model"), str) and e["model"] else ""
    return [f"{indent}agent's reading{who}, not the brief:"] + textwrap.wrap(
        " ".join(e["text"].split()), 96, initial_indent=indent + "  ", subsequent_indent=indent + "  ")


def restate_html(t, store=None):
    e = restatement(t, store)
    if not e:
        return ""
    who = f" ({esc(e['model'])})" if isinstance(e.get("model"), str) and e["model"] else ""
    return (f'<div class=restate><h3>Agent\'s reading</h3><p class=muted>An agent\'s plain restatement of '
            f'this brief{who}, from <code>ergon restate</code>; not part of the brief.</p>'
            f'<p>{esc(" ".join(e["text"].split()))}</p></div>')


def dep_layers(nodes, deps):
    """Column of each node: 0 with no dependency on the map, else one past its deepest one."""
    col = {}

    def depth(n, seen):
        if n in col:
            return col[n]
        if n in seen:  # a cycle: cut it here
            return 0
        seen = seen | {n}
        col[n] = max([depth(d, seen) + 1 for d in deps.get(n, []) if d in nodes] or [0])
        return col[n]

    for n in nodes:
        depth(n, frozenset())
    return col


MAP_COMP_CHARS = 22  # a box's components line, before it is cut with …


def task_comps(t, cmap):
    """The components t's touches: fall in (concepts.touch_components), in touches order, once each."""
    return list(dict.fromkeys(c for _, cs in _concepts.touch_components(t, cmap)["entries"] for c in cs))


def dep_map(proposed, tasks, flagged, label="the proposed tasks", cmap=None, anchor=True):
    """Proposed tasks and their depends: as inline SVG. A proposed task's box links to its card
    below (with anchor, else to its task page); a dependency that isn't on the map, or isn't
    proposed, links to its task page (a missing one, nowhere). With a concept map each task's box gets a third line, the
    components its touches fall in, cut to fit; the full list is in its <title>."""
    bh = MAP_H + 14 if cmap else MAP_H
    ids = [t["id"] for t in proposed]
    deps = {t["id"]: [d for d in t.get("depends") or [] if isinstance(d, str)] for t in proposed}
    nodes = list(dict.fromkeys(ids + [d for i in ids for d in deps[i]]))
    on_map = set(ids)
    col = dep_layers(set(nodes), deps)
    rows = {}
    for n in sorted(nodes, key=lambda n: (col[n], n)):
        rows.setdefault(col[n], []).append(n)
    pos = {n: (MAP_PAD + c * (MAP_W + MAP_GX), MAP_PAD + r * (bh + MAP_GY))
           for c, ns in rows.items() for r, n in enumerate(ns)}
    width = MAP_PAD * 2 + (max(rows) + 1) * (MAP_W + MAP_GX) - MAP_GX
    height = MAP_PAD * 2 + max(len(ns) for ns in rows.values()) * (bh + MAP_GY) - MAP_GY
    o = [f'<svg class=depmap viewBox="0 0 {width} {height}" width="{width}" height="{height}" role=img '
         f'aria-label="dependency map of {esc(label)}">']
    for i in ids:
        x2, y2 = pos[i]
        for d in deps[i]:
            x1, y1 = pos[d]
            sx, sy, ex, ey = x1 + MAP_W, y1 + bh / 2, x2, y2 + bh / 2
            mx = (sx + ex) / 2
            o.append(f'<path class=edge d="M{sx} {sy:.0f}C{mx:.0f} {sy:.0f} {mx:.0f} {ey:.0f} {ex} {ey:.0f}" />')
            o.append(f'<path class=arrow d="M{ex} {ey:.0f}l-6 -4v8z" />')
    for n in nodes:
        x, y = pos[n]
        t = tasks.get(n)
        status = t["status"] if t else "missing"
        cls = ["box", f"st-{status}"] + (["flag"] if n in flagged else [])
        title = f"{n} · {status}" + (f" · {t.get('epic')}" if t and t.get("epic") else "") \
            + (f" · {t.get('title') or ''}" if t else "") \
            + (f" · {len(flagged[n])} finding(s)" if n in flagged else "")
        label = f"{t.get('tier') or '?'} · {status}" if t else "no such task"
        comp = ""
        if cmap and t:
            cs = task_comps(t, cmap)
            line = ", ".join(cs) if cs else ("no component" if t.get("touches") else "no touches")
            title += f" · changes: {line}"
            if len(line) > MAP_COMP_CHARS:
                line = line[:MAP_COMP_CHARS - 1] + "…"
            comp = f'<text class=bcomp x={x + 8} y={y + 43}>{esc(line)}</text>'
        g = (f'<g class="{" ".join(cls)}"><title>{esc(title)}</title>'
             f'<rect x={x} y={y} width={MAP_W} height={bh} rx=6 />'
             f'<text class=bid x={x + 8} y={y + 15}>{esc(n)}</text>'
             f'<text class=bsub x={x + 8} y={y + 29}>{esc(label)}</text>{comp}'
             + (f'<circle class=mark cx={x + MAP_W - 12} cy={y + 12} r=7 /><text class=marktext x={x + MAP_W - 12} '
                f'y={y + 16} text-anchor=middle>!</text>' if n in flagged else "") + "</g>")
        if status == "proposed" and n in on_map and anchor:  # a proposed dependency outside the map has no card here
            g = f'<a href="#{esc(n)}">{g}</a>'
        elif t:
            g = f'<a href="/t/{esc(n)}">{g}</a>'
        o.append(g)
    o.append("</svg>")
    return "".join(o)


def by_epic(ts):
    """[(epic ID, its tasks)] in epic order, then (None, the tasks with no epic). Each group keeps
    the order of `ts`."""
    groups = {}
    for t in ts:
        groups.setdefault(str(t["epic"]) if t.get("epic") else None, []).append(t)
    return [(k, groups[k]) for k in sorted(k for k in groups if k)] + ([(None, groups[None])] if None in groups else [])


def epic_head(cls, prefix, k, n, epics):
    """The h3 over epic k's n tasks: a link to the epic, its title and the count. Its id is
    `<prefix>-<epic ID>`, or `<prefix>-none` for k None."""
    count = f' <span class=muted>({n} task{"s" if n != 1 else ""})</span>'
    if k is None:
        return f"<h3 class={cls} id={prefix}-none>No epic{count}</h3>"
    title = (epics.get(k) or {}).get("title")
    return (f'<h3 class={cls} id="{prefix}-{esc(k)}"><a href="/e/{esc(k)}">{esc(k)}</a>'
            + (f" {esc(title)}" if title else "") + f"{count}</h3>")


TM_PAD, TM_LINE, TM_HEAD, TM_IN, TM_CH = 8, 16, 22, 10, 6.6  # touch map: padding, row, header, indent, char width
TM_LANE = 8  # touch and arch maps: the width of one lane of uses arrows


def review_map():
    """(map, None) for the /review cards' change pictures, or (None, muted note HTML) when there is no
    `concepts` key or the map doesn't load. Read once per page."""
    if not _config.CONCEPTS:
        return None, (f'<span class=muted>no concept map: set <code>concepts = "&lt;path&gt;"</code> in '
                      f'{esc(_config.CONFIG_FILE)} to see where the touches fall</span>')
    cmap, errs = _concepts.read_map()
    if errs:
        return None, f'<span class=muted>the concept map does not load ({esc(errs[0])}); `ergon check` lists why</span>'
    return cmap, None


def use_links(cmap):
    """{(a, b)}: component a uses component b, in a concepts.check_map map."""
    return {(a, b) for a, c in cmap["components"].items() for b in c["uses"]}


def use_arrows(links, tops, edge, lane, marks):
    """The arrows of the uses links between the boxes in tops ({component id: top y}), and the
    width the picture needs for them. All boxes end at x=edge. Each arrow leaves a's box, runs down
    or up a lane right of x=lane and points back at b's box. Arrows share a lane only when their
    spans don't overlap. marks is arch_svg's. Returns ("", 0) with no link to draw, so a picture
    without one stays as it was."""
    spans = sorted(((tops[a] + 8, tops[b] + 14, a, b) for a, b in links if a in tops and b in tops),
                   key=lambda s: (abs(s[1] - s[0]), min(s[:2]), s[2], s[3]))
    lanes, out = [], []
    for y1, y2, a, b in spans:
        lo, hi = sorted((y1, y2))
        n = next((n for n, used in enumerate(lanes) if all(hi < u or lo > v for u, v in used)), len(lanes))
        if n == len(lanes):
            lanes.append([])
        lanes[n].append((lo, hi))
        m = marks.get(("uses", (a, b)))
        out.append(f'<g class="uses{" ch-" + m if m else ""}"><title>{esc(a)} uses {esc(b)}'
                   f'{" · " + m if m else ""}</title>'
                   f'<path class=edge d="M{edge} {y1}H{lane + 6 + n * TM_LANE}V{y2}H{edge}" />'
                   f'<path class=arrow d="M{edge} {y2}l6 -4v8z" />'
                   + (f'<text class=mk x={edge + 3} y={y1 - 2}>{AR_MARK[m]}</text>' if m else "") + "</g>")
    return "".join(out), len(lanes) * TM_LANE + 4 if lanes else 0


def touch_map(t, cmap):
    """t's touches: as inline SVG (concepts.touch_components). Component boxes sit under their
    concern, and each touches: entry is inside every component it falls in. A `concepts:` tag no
    entry reaches gets a dashed component. Entries in no component go in a "not in the map" box.
    Components that use any of these, directly or through others, are faded (concepts.used_by).
    An arrow goes from each drawn component to each drawn one it uses."""
    got = _concepts.touch_components(t, cmap)
    inside = {}
    for e, cs in got["entries"]:
        for c in cs:
            inside.setdefault(c, []).append(e)
    shown = set(inside) | set(got["untouched"])
    users = {c for c, _ in _concepts.used_by(shown, cmap)} - shown
    shown |= users
    comps = [c for c in cmap["components"].values() if c["id"] in shown]
    concerns = [k for k in cmap["concerns"] if any(c["concern"] == k for c in comps)]
    texts = [e for e, _ in got["entries"]] + [c["id"] + "  (tagged; no touch falls in it)" for c in comps] \
        + [f'{k} · {cmap["concerns"][k]["label"]}' for k in concerns] + ["not in the map"]
    width = round(TM_PAD * 2 + TM_IN * 2 + 8 + max(len(s) for s in texts) * TM_CH)
    o, y, tops = [], TM_PAD, {}

    def lines(x, y, es):
        return "".join(f'<text class=entry x={x + 8} y={y + TM_HEAD + n * TM_LINE + 11}>{esc(e)}</text>'
                       for n, e in enumerate(es))

    for k in concerns:
        top = y
        y += TM_HEAD
        parts = []
        for c in (c for c in comps if c["concern"] == k):
            es = inside.get(c["id"], [])
            unreached = c["id"] in got["untouched"]
            h = TM_HEAD + TM_LINE * len(es) + 4
            x, w = TM_PAD + TM_IN, width - 2 * (TM_PAD + TM_IN)
            tops[c["id"]] = y
            cls = " untouched" if unreached else " user" if c["id"] in users else ""
            parts.append(f'<g class="comp{cls}">'
                         f'<title>{esc(c["id"] + (" · " + c["label"] if c["label"] else ""))}'
                         f'{" · tagged, but no touches: entry falls in it" if unreached else ""}'
                         f'{" · not changed, but uses what is" if c["id"] in users else ""}</title>'
                         f'<rect x={x} y={y} width={w} height={h} rx=5 />'
                         f'<text class=cid x={x + 8} y={y + 15}>{esc(c["id"])}'
                         + (' <tspan class=warn>(tagged; no touch falls in it)</tspan>' if unreached else "")
                         + f'</text>{lines(x, y, es)}</g>')
            y += h + 6
        y += 2
        label = cmap["concerns"][k]["label"]
        o.append(f'<g class=concern><rect x={TM_PAD} y={top} width={width - 2 * TM_PAD} height={y - top} rx=7 />'
                 f'<text class=chead x={TM_PAD + 8} y={top + 15}>{esc(k)}'
                 + (f' <tspan class=clabel>· {esc(label)}</tspan>' if label else "") + "</text>" + "".join(parts) + "</g>")
        y += 8
    if got["outside"]:
        h = TM_HEAD + TM_LINE * len(got["outside"]) + 4
        o.append(f'<g class=outside><title>touches: entries no component\'s files match</title>'
                 f'<rect x={TM_PAD} y={y} width={width - 2 * TM_PAD} height={h} rx=7 />'
                 f'<text class=chead x={TM_PAD + 8} y={y + 15}>not in the map</text>{lines(TM_PAD, y, got["outside"])}</g>')
        y += h + 8
    height = y - 8 + TM_PAD
    arrows, room = use_arrows(use_links(cmap), tops, width - TM_PAD - TM_IN, width - TM_PAD, {})
    o.append(arrows)
    width += room
    return (f'<svg class=touchmap viewBox="0 0 {width} {height}" width="{width}" height="{height}" role=img '
            f'aria-label="where the touches of {esc(t["id"])} fall in the concept map">' + "".join(o) + "</svg>")


AR_MARK = {"added": "+", "removed": "\u2212", "changed": "~"}


def arch_svg(raw, marks, side, eid):
    """One side (before or after) of an epic's planned architecture as inline SVG: the raw map
    (concepts.toml shape) through concepts.check_map, so only well-formed entries are drawn;
    component boxes under their concern. marks maps ("concern"|"component", id) to added,
    removed or changed: a marked entry gets its sign and class, and a marked component lists its
    files; an unmarked one is its id only, so the change stands out in a big map.
    marks holds a uses link's mark under the key "uses" and the pair of ids. Only a marked link
    gets an arrow. A component's hover title lists its unmarked uses, and a marked component
    says how many components of this side use it."""
    cmap = _concepts.check_map(raw)[0]
    comps = list(cmap["components"].values())
    concerns = list(cmap["concerns"].values())

    def sign(kind, i):
        m = marks.get((kind, i))
        return (m, f"{AR_MARK[m]} ") if m else (None, "")

    # check_map's uses name only other components of this map, each once, so both ends are drawn.
    links = use_links(cmap)
    users = collections.Counter(b for _, b in links)
    used = {i: f" \u00b7 used by {n}" for i, n in users.items() if sign("component", i)[0]}
    texts = [f"~ {c['id']} \u00b7 {c['label']}{used.get(c['id'], '')}" for c in comps] \
        + ["   " + f for c in comps for f in c["files"]] \
        + [f"~ {k['id']} \u00b7 {k['label']}" for k in concerns] + [f"{side} (no component)"]
    width = round(TM_PAD * 2 + TM_IN * 2 + 8 + max(len(s) for s in texts) * TM_CH)
    o, y, tops = [], TM_PAD, {}
    for k in concerns:
        top = y
        y += TM_HEAD
        parts = []
        for c in (c for c in comps if c["concern"] == k["id"]):
            tops[c["id"]] = y
            m, mk = sign("component", c["id"])
            files = c["files"] if m else []
            h = 20 + TM_LINE * len(files) + (4 if files else 0)
            x, w = TM_PAD + TM_IN, width - 2 * (TM_PAD + TM_IN)
            same = [u for u in c["uses"] if ("uses", (c["id"], u)) not in marks]
            title = " \u00b7 ".join([c["id"]] + ([c["label"]] if c["label"] else []) + ([m] if m else [])
                                    + ([", ".join(c["files"])] if c["files"] else [])
                                    + (["uses: " + ", ".join(same)] if same else []))
            parts.append(f'<g class="comp{" ch-" + m if m else ""}"><title>{esc(title)}</title>'
                         f'<rect x={x} y={y} width={w} height={h} rx=5 />'
                         f'<text class=cid x={x + 8} y={y + 14}>'
                         + (f'<tspan class=mk>{esc(mk)}</tspan>' if mk else "") + esc(c["id"])
                         + (f' <tspan class=clabel>\u00b7 {esc(c["label"])}</tspan>' if c["label"] else "")
                         + (f'<tspan class=clabel>{used[c["id"]]}</tspan>' if c["id"] in used else "") + "</text>"
                         + "".join(f'<text class=entry x={x + 8} y={y + 20 + n * TM_LINE + 11}>{esc(f)}</text>'
                                   for n, f in enumerate(files)) + "</g>")
            y += h + 4
        y += 4
        m, mk = sign("concern", k["id"])
        o.append(f'<g class="concern{" ch-" + m if m else ""}"><rect x={TM_PAD} y={top} width={width - 2 * TM_PAD} '
                 f'height={y - top} rx=7 /><text class=chead x={TM_PAD + 8} y={top + 15}>'
                 + (f'<tspan class=mk>{esc(mk)}</tspan>' if mk else "") + esc(k["id"])
                 + (f' <tspan class=clabel>\u00b7 {esc(k["label"])}</tspan>' if k["label"] else "") + "</text>"
                 + "".join(parts) + "</g>")
        y += 8
    if not concerns:
        o.append(f'<text class=clabel x={TM_PAD} y={y + 12}>{esc(side)} (no component)</text>')
        y += 24
    height = y - 8 + TM_PAD
    drawn = {x for x in links if ("uses", x) in marks}
    arrows, room = use_arrows(drawn, tops, width - TM_PAD - TM_IN, width - TM_PAD, marks)
    o.append(arrows)
    width += room
    return (f'<svg class=archmap viewBox="0 0 {width} {height}" width="{width}" height="{height}" role=img '
            f'aria-label="{esc(eid)} architecture {esc(side)}">' + "".join(o) + "</svg>")


def arch_block(eid, e, tasks):
    """Epic eid's planned architecture from the newest `ergon arch` file (concepts.latest_arch):
    a before and an after picture with added, removed and changed components and concerns marked,
    a muted stale line when the epic's brief or touches changed since, a muted line when it plans
    no change, and one naming `ergon arch E-NNN` when there's no file. Serve runs nothing."""
    _, d = _concepts.latest_arch(eid)
    if not d:
        return f'<p class="muted arch">no planned architecture yet: <code>ergon arch {esc(eid)}</code></p>'
    when = f'planned {esc(d.get("generated"))} by {esc(d.get("model"))}'
    stale = _concepts.arch_stale(dict(e, id=eid), tasks, d)
    out = ([f'<p class="muted arch stale">stale: the epic\'s brief or its tasks\' touches changed since this was '
            f'{when}; <code>ergon arch {esc(eid)}</code> plans it again</p>'] if stale else [])
    diff = _concepts.map_diff(d.get("before"), d["after"])
    if not diff:
        out.append(f'<p class="muted arch">no architecture change planned <span class=muted>({when})</span></p>')
        return "".join(out)
    marks = {(kind, i): m for kind in ("concern", "component") for m, ids in diff.get(kind, {}).items() for i in ids}
    old, new = (use_links(_concepts.check_map(d.get(k))[0]) for k in ("before", "after"))
    marks.update({("uses", x): "added" for x in new - old})
    marks.update({("uses", x): "removed" for x in old - new})
    before = {k: m for k, m in marks.items() if m != "added"}
    after = {k: m for k, m in marks.items() if m != "removed"}
    ign = diff.get("ignore")
    same = len(old & new)  # in both maps, so each side hides the same number
    out.append('<div class=archpair>'
               f'<figure><figcaption>before</figcaption>{arch_svg(d.get("before"), before, "before", eid)}</figure>'
               f'<figure><figcaption>after</figcaption>{arch_svg(d["after"], after, "after", eid)}</figure></div>'
               '<p class=legend><b>+</b> added <b>\u2212</b> removed <b>~</b> changed; a marked component lists its '
               'files, hover any for its label and files'
               + ("; an arrow points from a component to one it uses, and shows only an added or removed link"
                  if old ^ new else "")
               + (f". Each side hides {same} unchanged uses link{'' if same == 1 else 's'}; "
                  "hover a component to see them" if same else "")
               + (". [[ignore]] entries " + esc("; ".join(f"{m} {', '.join(ids)}" for m, ids in ign.items() if ids))
                  if ign else "")
               + (f". {when}" if not stale else "") + ".</p>")
    return "".join(out)


# diagram_svg: padding, box height, diamond height, gap in a layer, gap between layers, back-edge lane, arrowhead
DG_PAD, DG_H, DG_DH, DG_GAP, DG_ROW, DG_LANE, DG_HEAD = 12, 28, 40, 24, 44, 12, 7
DG_LOOP = 24  # how far a self-message's loop reaches right of its lifeline


def _dg_num(x):
    """A coordinate as short, fixed text: one decimal, no trailing ".0"."""
    s = f"{round(x, 1):.1f}"
    return s[:-2] if s.endswith(".0") else s


def _dg_layers(ids, edges):
    """(layer of each node id, set of back-edge indexes) for diagram_svg. A depth-first walk from
    the nodes with no incoming edge, then from every other node, each in `ids` order, follows the
    edges in list order. An edge into a node still on the walk's stack is a back edge. Without the
    back edges the graph has no cycle, so each node's layer is its longest path from a root."""
    out = {i: [] for i in ids}
    has_in = {e["to"] for e in edges if e["to"] != e["from"]}
    for n, e in enumerate(edges):
        out[e["from"]].append((n, e["to"]))
    state, back = {}, set()

    def walk(v):  # recursion depth is at most diagram.MAX_NODES (40)
        state[v] = "open"
        for n, w in out[v]:
            if state.get(w) == "open":
                back.add(n)
            elif w not in state:
                walk(w)
        state[v] = "done"

    for v in [i for i in ids if i not in has_in] + list(ids):
        if v not in state:
            walk(v)
    preds = {i: [] for i in ids}
    for n, e in enumerate(edges):
        if n not in back:
            preds[e["to"]].append(e["from"])
    layer = {}

    def depth(v):
        if v not in layer:
            layer[v] = max((depth(u) + 1 for u in preds[v]), default=0)
        return layer[v]

    for v in ids:
        depth(v)
    return layer, back


def _dg_sign(x):
    """(class, sign) of a diagram item's mark, both "" for an unmarked one."""
    m = x["mark"]
    return (f" ch-{m}", f"{AR_MARK[m]} ") if m in AR_MARK else ("", "")


def _dg_text(mk, text):
    return (f"<tspan class=mk>{esc(mk)}</tspan>" if mk else "") + esc(text)


def _dg_head(p, q):
    """An arrowhead polygon at p for a line coming from q."""
    n = ((p[0] - q[0]) ** 2 + (p[1] - q[1]) ** 2) ** 0.5
    ux, uy = (p[0] - q[0]) / n, (p[1] - q[1]) / n
    bx, by = p[0] - ux * DG_HEAD, p[1] - uy * DG_HEAD
    pts = [p, (bx - uy * 4, by + ux * 4), (bx + uy * 4, by - ux * 4)]
    return '<polygon class=head points="' + " ".join(f"{_dg_num(a)},{_dg_num(b)}" for a, b in pts) + '" />'


def _dg_wrap(d, width, height, body):
    kind = d["kind"]
    return (f'<svg class="diagram {kind}" viewBox="0 0 {width} {height}" width="{width}" height="{height}" '
            f'role=img aria-label="{kind} diagram: {esc(d["title"])}">' + body + "</svg>")


def _dg_sequence(d):
    """diagram_svg for a checked sequence diagram. Actors are columns in `actors` order, and messages
    are rows in `messages` order. A column is as wide as its header and the text of each message
    that starts or ends there. So the text between two lifelines fits between them. A self-message
    label starts at its lifeline, so it counts twice. A label that spans more columns crosses the
    lifelines between."""
    actors, messages = d["actors"], d["messages"]
    box, col = {}, {}  # id: header box width, column width
    for x in actors:
        box[x["id"]] = round(len(_dg_sign(x)[1] + x["text"]) * TM_CH) + 20
        col[x["id"]] = box[x["id"]] + DG_GAP
    for m in messages:
        tw = round(len(_dg_sign(m)[1] + m["text"]) * TM_CH)
        need = max(2 * tw, 2 * DG_LOOP) + 12 if m["from"] == m["to"] else tw + 12
        for end in (m["from"], m["to"]):
            col[end] = max(col[end], need)
    at, left = {}, DG_PAD  # id: lifeline x
    for x in actors:
        at[x["id"]] = left + col[x["id"]] / 2
        left += col[x["id"]]
    top = DG_PAD + DG_H
    bottom = top + DG_ROW * len(messages) + DG_PAD
    o = []
    for x in actors:
        cls, mk = _dg_sign(x)
        cx, w = at[x["id"]], box[x["id"]]
        o.append(f'<g class="node actor{cls}">'
                 f"<line class=life x1={_dg_num(cx)} y1={top} x2={_dg_num(cx)} y2={bottom} />"
                 f"<rect class=s x={_dg_num(cx - w / 2)} y={DG_PAD} width={w} height={DG_H} rx=4 />"
                 f"<text x={_dg_num(cx)} y={_dg_num(DG_PAD + DG_H / 2 + 4)}>{_dg_text(mk, x['text'])}</text></g>")
    for n, m in enumerate(messages):
        cls, mk = _dg_sign(m)
        a, b, y = at[m["from"]], at[m["to"]], top + DG_ROW * n
        if m["from"] == m["to"]:
            cls = " self" + cls
            pts = [(a, y + 22), (a + DG_LOOP, y + 22), (a + DG_LOOP, y + 36), (a, y + 36)]
            line = '<polyline class=s points="' + " ".join(f"{_dg_num(p)},{_dg_num(q)}" for p, q in pts) + '" />'
            lab = (a + 4, y + 16)
        else:
            pts = [(a, y + 30), (b, y + 30)]
            line = f"<line class=s x1={_dg_num(a)} y1={y + 30} x2={_dg_num(b)} y2={y + 30} />"
            lab = ((a + b) / 2, y + 24)
        o.append(f'<g class="edge message{cls}">{line}{_dg_head(pts[-1], pts[-2])}'
                 f"<text x={_dg_num(lab[0])} y={_dg_num(lab[1])}>{_dg_text(mk, m['text'])}</text></g>")
    return _dg_wrap(d, round(left + DG_PAD), bottom + DG_PAD, "".join(o))


def diagram_svg(d):
    """One diagram (diagram.check_reply's schema) as inline SVG, or "" for a diagram that fails
    check_reply. _dg_sequence draws a sequence diagram. In the other kinds, layers run top to bottom
    by longest path from the roots. Nodes keep their `nodes` order in a layer, and a back edge goes up the right side.
    A marked node or edge gets class ch-<mark> and its AR_MARK sign.

    Invariants: the output is a pure function of d, so the same JSON gives the same bytes. Every
    string goes through esc(). Styling is by class only (serve.css), never a style= attribute,
    since the CSP allows nonce styles only. Arrowheads are polygons, not <marker> elements, whose
    ids would clash when one page holds several SVGs."""
    from . import diagram as _diagram  # diagram imports serve, so not at module level
    if _diagram.check_reply({"change": True, "diagrams": [d]}):
        return ""
    if d["kind"] == "sequence":
        return _dg_sequence(d)
    kind, nodes, edges = d["kind"], d["nodes"], d["edges"]
    ids = [x["id"] for x in nodes]
    layer, back = _dg_layers(ids, edges)

    box = {}  # id: [shape, width, height, centre x, centre y]
    for x in nodes:
        shape = x["shape"] if kind == "flowchart" else "state"
        tw = len(_dg_sign(x)[1] + x["text"]) * TM_CH
        box[x["id"]] = ([shape, round(tw * 1.5) + 30, DG_DH, 0, 0] if shape == "decision"
                        else [shape, round(tw) + 20, DG_H, 0, 0])
    rows = [[i for i in ids if layer[i] == k] for k in range(max(layer.values(), default=-1) + 1)]
    row_w = [sum(box[i][1] for i in r) + DG_GAP * (len(r) - 1) for r in rows]
    inner = max(row_w, default=0)
    y = DG_PAD
    for r, w in zip(rows, row_w):
        h = max(box[i][2] for i in r)
        x = DG_PAD + (inner - w) / 2
        for i in r:
            box[i][3], box[i][4] = x + box[i][1] / 2, y + h / 2
            x += box[i][1] + DG_GAP
        y += h + DG_ROW
    height = (y - DG_ROW if rows else y) + DG_PAD
    right = DG_PAD + inner + DG_LANE * len(back)

    def side(i, dy):
        """The x where a horizontal line dy below node i's centre meets its right side."""
        shape, w, h, cx, _ = box[i]
        return cx + w / 2 * (1 - abs(dy) / (h / 2) if shape == "decision" else 1)

    o, lane = [], 0
    for n, e in enumerate(edges):
        cls, mk = _dg_sign(e)
        s, t = box[e["from"]], box[e["to"]]
        if n in back:
            lane += 1
            lx = DG_PAD + inner + DG_LANE * lane
            pts = [(side(e["from"], 5), s[4] + 5), (lx, s[4] + 5), (lx, t[4] - 5), (side(e["to"], -5), t[4] - 5)]
            line = '<polyline class=s points="' + " ".join(f"{_dg_num(a)},{_dg_num(b)}" for a, b in pts) + '" />'
            lab = (lx + 3, (s[4] + t[4]) / 2 + 4)
        else:
            pts = [(s[3], s[4] + s[2] / 2), (t[3], t[4] - t[2] / 2)]
            line = (f"<line class=s x1={_dg_num(pts[0][0])} y1={_dg_num(pts[0][1])} "
                    f"x2={_dg_num(pts[1][0])} y2={_dg_num(pts[1][1])} />")
            lab = ((pts[0][0] + pts[1][0]) / 2 + 4, (pts[0][1] + pts[1][1]) / 2 + 4)
        label = mk + e.get("text", "")
        o.append(f'<g class="edge{cls}">{line}{_dg_head(pts[-1], pts[-2])}'
                 + (f"<text x={_dg_num(lab[0])} y={_dg_num(lab[1])}>{_dg_text(mk, e.get('text', ''))}</text>"
                    if label else "") + "</g>")
        right = max(right, lab[0] + len(label) * TM_CH)
    for x in nodes:
        cls, mk = _dg_sign(x)
        shape, w, h, cx, cy = box[x["id"]]
        if shape == "decision":
            pts = [(cx, cy - h / 2), (cx + w / 2, cy), (cx, cy + h / 2), (cx - w / 2, cy)]
            body = '<polygon class=s points="' + " ".join(f"{_dg_num(a)},{_dg_num(b)}" for a, b in pts) + '" />'
        else:
            rx = {"start": " rx=14", "end": " rx=14", "state": " rx=6"}.get(shape, "")
            body = (f"<rect class=s x={_dg_num(cx - w / 2)} y={_dg_num(cy - h / 2)} width={w} height={h}{rx} />")
        o.append(f'<g class="node {shape}{cls}">{body}'
                 f"<text x={_dg_num(cx)} y={_dg_num(cy + 4)}>{_dg_text(mk, x['text'])}</text></g>")
    width = round(right + DG_PAD)
    height = round(height)
    return _dg_wrap(d, width, height, "".join(o))


MOCK_TONES = ("neutral", "good", "warn", "bad")


def mock_nodes(nodes):
    """A mock body's layout nodes (mock.check_body's schema) as HTML. Every string is escaped and
    only the known node types and tones are drawn, so a mock adds no markup of its own."""
    o = []
    for n in nodes if isinstance(nodes, list) else []:
        kind = n.get("type") if isinstance(n, dict) else None
        if kind == "heading":
            lvl = n.get("level") if n.get("level") in (1, 2, 3) else 3
            o.append(f'<p class="mh mh{lvl}">{esc(n.get("text"))}</p>')
        elif kind == "text":
            o.append(f'<pre class=mtext>{esc(n.get("text"))}</pre>' if n.get("mono") is True
                     else f'<p class=mtext>{esc(n.get("text"))}</p>')
        elif kind == "table":
            cols = n.get("columns") if isinstance(n.get("columns"), list) else []
            rows = n.get("rows") if isinstance(n.get("rows"), list) else []
            o.append('<div class=table><table class=mtable><thead><tr>' + "".join(f"<th>{esc(c)}</th>" for c in cols)
                     + "</tr></thead><tbody>"
                     + "".join("<tr>" + "".join(f"<td>{esc(c)}</td>" for c in r) + "</tr>"
                               for r in rows if isinstance(r, list))
                     + "</tbody></table></div>")
        elif kind == "list":
            items = n.get("items") if isinstance(n.get("items"), list) else []
            o.append("<ul class=mlist>" + "".join(f"<li>{esc(x)}</li>" for x in items) + "</ul>")
        elif kind == "box":
            title = f'<p class=mtitle>{esc(n["title"])}</p>' if n.get("title") else ""
            o.append(f"<div class=mbox>{title}{mock_nodes(n.get('children'))}</div>")
        elif kind == "badge":
            tone = n.get("tone") if n.get("tone") in MOCK_TONES else "neutral"
            o.append(f'<span class="mbadge tone-{tone}">{esc(n.get("text"))}</span>')
    return "".join(o)


def option_mocks(t, opts, page_open):
    """{lens: html} of each lens option's mock (T-324) from the newest `ergon mock` file, when that
    file was drawn per option and t's change someone can see; {} otherwise, and lens_grid then
    shows what it showed before. A current mock is a `<details>` (open when page_open) drawn by
    mock_nodes; a stale one (mock.option_stale: that option or the rest of the brief changed since)
    is not drawn, only named with the command that draws it again; an option the file has no mock
    for says so. Serve only reads the file; it never serves it or runs anything."""
    from . import mock as _mock  # mock imports serve, so not at the top
    if not _mock.visible(t):
        return {}
    _, d = _mock.latest_mock(t["id"])
    if not d or "options" not in d:
        return {}
    tid, when = esc(t["id"]), esc(d.get("generated"))
    out = {}
    for x in opts:
        if not isinstance(x, _tasks.LensOption):
            continue
        entry = d["options"].get(x.lens)
        if not entry:
            out[x.lens] = (f'<p class="muted mock">no mock for this option: <code>ergon mock {tid}</code> '
                           f'draws one</p>')
        elif _mock.option_stale(t, x, entry):
            out[x.lens] = (f'<p class="muted mstale-note"><span class=mstale>mock stale</span>: this option or the '
                           f'brief changed since its mock was generated {when}; <code>ergon mock {tid}</code> '
                           f'draws it again</p>')
        else:
            body = entry["body"]
            out[x.lens] = (f'<details class=mock{" open" if page_open else ""}><summary>mock <span class=muted>'
                           f'· in {esc(body.get("where"))} · generated {when}'
                           + (f' by {esc(d.get("model"))}' if d.get("model") else "")
                           + f'</span></summary><div class=mockbody>{mock_nodes(body.get("nodes"))}</div></details>')
    return out


def mock_block(t, page_open):
    """Task t's planned result from the newest `ergon mock` file (mock.latest_mock), for a task whose
    change someone can see (mock.visible); "" for any other. A `<details>` whose summary gives the
    mock's format, where it appears, when it was generated and whether it is stale (the brief changed
    since), open under a "Planned result" heading on the task page, closed with that label as its
    summary on a /review card. With no file, a muted line naming
    `ergon mock T-NNN`. A file drawn per option (T-324) is shown by option_mocks in the options'
    columns, so here it is only pointed at (or named stale when t has no lens options now). Serve
    only reads the file; it never serves it or runs anything."""
    from . import mock as _mock  # mock imports serve (brief_hash), so not at the top
    if not _mock.visible(t):
        return ""
    tid = esc(t["id"])
    head = "<h2>Planned result</h2>" if page_open else ""
    _, d = _mock.latest_mock(t["id"])
    if not d:
        return (head + f'<p class="muted mock">{"" if page_open else "<b>Planned result</b>: "}no mock yet: '
                f'<code>ergon mock {tid}</code></p>')
    if "options" in d:  # drawn per option: option_mocks shows each in its column
        label = "" if page_open else "<b>Planned result</b>: "
        if _mock.lens_options(t):
            return head + f'<p class="muted mock">{label}drawn per option, in each option\'s column under Options</p>'
        return (head + f'<p class="muted mock">{label}<span class=mstale>stale</span>: the newest mock was drawn per '
                f'option and this task has no lens options now; <code>ergon mock {tid}</code> draws it again</p>')
    stale = _mock.mock_stale(t, d)
    when = esc(d.get("generated"))
    body = d.get("body") or {}
    summary = (("mock" if page_open else "<b>Planned result</b>") + f' <span class=muted>· {esc(d.get("format"))} · in {esc(body.get("where"))}'
               f' · generated {when}' + (f' by {esc(d.get("model"))}' if d.get("model") else "") + "</span>"
               + (' <span class=mstale>stale</span>' if stale else ""))
    note = (f'<p class="muted mstale-note">stale: the brief changed since this mock was generated {when}; '
            f'<code>ergon mock {tid}</code> draws it again</p>' if stale else "")
    return (head + f'<details class=mock{" open" if page_open else ""}><summary>{summary}</summary>{note}'
            f'<div class=mockbody>{mock_nodes(body.get("nodes"))}</div></details>')


def diagram_block(item, tasks, page_open):
    """Task or epic `item`'s flow diagrams from the newest valid `ergon diagram` file
    (diagram.latest_diagram), drawn with diagram_svg in a `<details>`: open when page_open, else
    closed with "Flow" in its summary, as a /review card wants. A stale file is still drawn, with a
    stale mark in the summary and a note. With no file, a muted line naming `ergon diagram <ID>` for
    a proposed task or a proposed or open epic, and "" for any other item. The caller adds the
    heading. Serve only reads the file; it never serves it or runs anything."""
    from . import diagram as _diagram  # diagram imports serve, so not at module level
    iid = esc(item["id"])
    label = "" if page_open else "<b>Flow</b>: "
    _, d = _diagram.latest_diagram(item["id"])
    if not d:
        wanted = _concepts.ARCH_OPEN if _tasks.is_epic(item) else (_diagram.OPEN,)
        if item.get("status") not in wanted:
            return ""
        return f'<p class="muted diagrams">{label}no diagram yet: <code>ergon diagram {iid}</code></p>'
    stale = _diagram.diagram_stale(item, tasks, d)
    when = f'{esc(d.get("generated"))} by {esc(d.get("model"))}'
    summary = (("diagrams" if page_open else "<b>Flow</b>") + f' <span class=muted>· generated {when}</span>'
               + (' <span class=mstale>stale</span>' if stale else ""))
    what = "the epic's brief or its tasks' briefs" if _tasks.is_epic(item) else "the brief"
    note = (f'<p class="muted mstale-note">stale: {what} changed since this diagram was generated {when}; '
            f'<code>ergon diagram {iid}</code> draws it again</p>' if stale else "")
    if not d["change"]:
        body = f'<p class=muted>the work plans no behaviour change <span class=muted>(generated {when})</span></p>'
    else:
        body = "".join(f'<figure><figcaption>{esc(x["title"])}</figcaption><div class=mapwrap>{diagram_svg(x)}</div>'
                       "</figure>" for x in d["diagrams"])
        body += '<p class=legend><b>+</b> added <b>\u2212</b> removed <b>~</b> changed</p>'
    return f'<details class=diagrams{" open" if page_open else ""}><summary>{summary}</summary>{note}{body}</details>'


def change_row(t, mapstate):
    """The card's `change` row: touch_map, or the muted note review_map gave, or a note for no touches."""
    cmap, note = mapstate
    if note:
        body = note
    elif not t.get("touches"):
        body = '<span class=muted>no touches: nothing to place on the map</span>'
    else:
        body = f"<div class=touchwrap>{touch_map(t, cmap)}</div>"
    return f'<tr><th>change</th><td class=why>{body}</td></tr>'


def review_card(t, tasks, found, mapstate=None, store=None):
    deps = t.get("depends") or []
    dep_html = ", ".join(f'{link_ids(esc(d), tasks)} <span class=muted>({esc(tasks.get(d, {}).get("status", "missing"))})</span>'
                         for d in deps) or '<span class=muted>none</span>'
    touches = ", ".join(f"<code>{esc(p)}</code>" for p in t.get("touches") or []) or '<span class=muted>none</span>'
    body = no_options(t.get("_body") or "")
    what, done = section(body, "What"), section(body, "Done when")
    if what is None and done is None:
        brief = markdown(body, tasks)
    else:
        brief = (f"<h3>What</h3>{markdown(what or '', tasks) if not blank(what) else '<p class=muted>empty</p>'}"
                 f"<h3>Done when</h3>{markdown(done or '', tasks) if not blank(done) else '<p class=muted>empty</p>'}")
        # the digest covers every section but Notes, so show the others too (T-481)
        seen = {"what", "done when", "notes"}
        for name in re.findall(r"^##[ \t]+(.*?)[ \t]*$", body, re.M):
            if name.lower() not in seen:
                seen.add(name.lower())
                text = section(body, name)
                brief += f"<h3>{esc(name)}</h3>{markdown(text, tasks) if not blank(text) else '<p class=muted>empty</p>'}"
    flag = (f' <a class=nfind href="#find-{esc(t["id"])}">{len(found)} finding(s)</a>' if found else "")
    sc = prio_score(t, tasks)
    prio = ""
    if sc is not None:
        graded = t.get("cod") not in (None, "")
        parts = (f"cod {_priority.cod(t):g}" if graded else "not graded (neutral 50)") \
            + f", unblocks {_priority.unblocks(t, tasks)}, size {_priority.SIZE[t.get('tier')]}"
        prio = (f'<tr><th>priority</th><td>{sc:.1f} <span class=muted>({esc(parts)})</span></td></tr>'
                + (f'<tr><th>cod_why</th><td class=why>{link_ids(esc(str(t["cod_why"])), tasks)}</td></tr>'
                   if t.get("cod_why") else ""))
    return (f'<section class=card id="{esc(t["id"])}"><div class=head><a class=id href="/t/{esc(t["id"])}">{esc(t["id"])}</a>'
            f'<span class=tier>{esc(t.get("tier"))}</span>{cat_span(t)}<b class=ctitle>{esc(t.get("title"))}</b>{flag}</div>'
            f'<div class=table><table><tbody>{prio}'
            f'<tr><th>tier_why</th><td class=why>{link_ids(esc(t.get("tier_why") or ""), tasks) or "<span class=muted>empty</span>"}</td></tr>'
            f'<tr><th>depends</th><td class=why>{dep_html}</td></tr>'
            f'<tr><th>touches</th><td class=why>{touches}</td></tr>'
            + change_row(t, mapstate or review_map())
            + (f'<tr><th>epic</th><td><a href="/e/{esc(t["epic"])}">{esc(t["epic"])}</a></td></tr>' if t.get("epic") else "")
            + (f'<tr><th>source</th><td class=why>{link_ids(esc(t["source"]), tasks)}</td></tr>' if t.get("source") else "")
            + f'</tbody></table></div><div class=brief>{brief}</div>{restate_html(t, store)}{options_html(t)}{mock_block(t, page_open=False)}{diagram_block(t, tasks, page_open=False)}</section>')


def quiz_html(tasks, shown=lambda t: True):
    """The quiz section. shown(task) limits it to some proposed tasks: /review leaves out the tasks of epics."""
    name, data = latest_quiz()
    if data is None:
        return ('<p class=muted>No quiz yet. Run <code>ergon quiz</code>: it asks the configured agent for questions '
                'on these briefs and saves them under <code>' + esc(quiz_dir().relative_to(_config.HOME).as_posix())
                + '/</code>. This page never runs it.</p>')
    qs, stale = current_questions(data, tasks)
    qs = [q for q in qs if shown(tasks[q["task"]])]
    note = (f' {stale} older question(s) hidden: their task changed or is no longer proposed.' if stale else "")
    missing = sorted(i for i, t in tasks.items() if t["status"] == "proposed" and shown(t) and i not in {q["task"] for q in qs})
    if missing:
        note += " No current question on " + link_ids(esc(", ".join(missing)), tasks) + "."
    head = (f'<p class=muted>From {esc(name)}{" (" + esc(data.get("model")) + ")" if data.get("model") else ""}.'
            f'{note} Run <code>ergon quiz</code> again for the rest. Scored here in the page; nothing is sent.</p>')
    return head + quiz_block(qs, lambda tid: f"#{tid}") if qs else head


def quiz_block(qs, href):
    """The questions, for serve.js to score; href(task ID) is where a question's task is read.
    Invariant: one quiz per page, because serve.js finds it by id."""
    o = [f'<div id=quiz class=quiz data-total="{len(qs)}"><p class=score id=quiz-score>0 of {len(qs)} answered</p>']
    for n, q in enumerate(qs, 1):
        tid = esc(q["task"])
        to = href(tid)
        page_link = f' · <a href="/t/{tid}">its page</a>' if to != f"/t/{tid}" else ""
        o.append(f'<div class=q data-answer="{q["answer"]}"><p class=qtext><span class=muted>{n}.</span> '
                 f'<a href="{to}">{tid}</a> {esc(q["question"])}</p><div class=opts>')
        o.extend(f'<button type=button class=opt data-i="{i}">{esc(opt)}</button>' for i, opt in enumerate(q["options"]))
        o.append(f'</div><p class=explain hidden><b class=verdict></b> {esc(q["explanation"])} '
                 f'<a href="{to}">Read {tid}</a>{page_link}</p></div>')
    o.append("</div>")
    return "".join(o)


OPEN_STATUSES = ("proposed", "ready", "doing", "review", "blocked")


def review_groups(proposed, tasks):
    """(groups, independent). A group is a list of 2+ proposed tasks joined through depends: links,
    each taken both ways, where every task on a link is open. Groups come largest first, then by
    lowest ID; inside one, dependency layer then ID. The rest are the independent ones, by priority score."""
    is_open = lambda i: tasks.get(i, {}).get("status") in OPEN_STATUSES
    parent = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for t in tasks.values():
        if t["status"] not in OPEN_STATUSES:
            continue
        find(t["id"])
        for d in t.get("depends") or []:
            if is_open(d):
                parent[find(t["id"])] = find(d)
    comps = {}
    for t in proposed:
        comps.setdefault(find(t["id"]), []).append(t)
    groups = [ts for ts in comps.values() if len(ts) >= 2]
    in_group = {t["id"] for ts in groups for t in ts}
    out = []
    for ts in groups:
        col = dep_layers({t["id"] for t in ts}, {t["id"]: t.get("depends") or [] for t in ts})
        out.append(sorted(ts, key=lambda t: (col[t["id"]], _tasks.id_key(t["id"]))))
    out.sort(key=lambda ts: (-len(ts), min(_tasks.id_key(t["id"]) for t in ts)))
    return out, sorted((t for t in proposed if t["id"] not in in_group), key=lambda t: prio_key(t, tasks))


def group_header(ts, tasks):
    ids = {t["id"] for t in ts}
    col = dep_layers(ids, {t["id"]: t.get("depends") or [] for t in ts})
    layers = {}
    for t in ts:
        layers.setdefault(col[t["id"]], []).append(t["id"])
    chain = " → ".join(", ".join(sorted(v)) for _, v in sorted(layers.items()))
    h = [f'<h3 class=ghead id="g-{esc(min(ids))}">{link_ids(esc(chain), tasks)}</h3>']
    waits = sorted({d for t in ts for d in t.get("depends") or []
                    if d not in ids and tasks.get(d, {}).get("status") in OPEN_STATUSES})
    notes = []
    if waits:
        notes.append("waits on " + ", ".join(f'{link_ids(esc(d), tasks)} ({esc(tasks[d]["status"])})' for d in waits))
    epics = {t.get("epic") for t in ts}
    epic = epics.pop() if len(epics) == 1 else None
    if epic:
        notes.append(f'epic <a href="/e/{esc(epic)}">{esc(epic)}</a>')
    elif len(ts) >= 3:
        notes.append(f"{len(ts)} linked tasks, no epic")
    if notes:
        h.append(f'<p class=muted>{"; ".join(notes)}</p>')
    cmd = " ".join(i for i in sorted(ids) if TASK_ID.fullmatch(i) and not needs_choice(tasks[i]))
    if cmd:
        h.append(f'<p class=muted>For this group:</p><code class=cmd>{esc("ergon approve " + cmd)}</code>')
    first = [i for i in sorted(ids) if needs_choice(tasks[i])]
    if first:
        h.append(f'<p class=muted>Choose first: {link_ids(esc(", ".join(first)), tasks)}</p>')
    return "".join(h)


EPIC_ID = re.compile(r"E-\d{3,}")


def epic_briefs(epics):
    """Epics whose brief awaits a human: proposed, or (shared mode) open with no signed approval that verifies, stamped or not."""
    apr = _gitops.approvals()  # None outside shared mode; never raises
    return sorted((e for e in epics.values()
                   if e.get("status") not in ("dropped", "done") and _tasks.epic_problem(e, apr)
                   and EPIC_ID.fullmatch(str(e.get("id")))), key=lambda e: _tasks.id_key(e["id"]))


def epic_cards(briefs):
    b = [f"<h2 id=epics>Proposed epics ({len(briefs)})</h2>",
         "<p class=muted>Approving an epic approves its brief and opens it; its tasks wait until then. "
         "This page approves nothing. From your own terminal:</p>",
         f"<code class=cmd>{esc('ergon approve ' + ' '.join(e['id'] for e in briefs))}</code>"]
    for e in briefs:
        b.append(f'<section class=card id="{esc(e["id"])}"><h3>{esc(e["id"])} {esc(e.get("title"))}'
                 f' <span class=tier>{esc(e.get("status"))}</span></h3>')
        for name in ("Why", "When it's done", "Goal", "Out of scope", "Constraints"):
            text = section(e.get("_body") or "", name)
            b.append(f"<h4>{name}</h4>" + (f"<pre>{esc(text)}</pre>" if text and not blank(text) else "<p class=muted>empty</p>"))
        b.append("</section>")
    return b


def task_cards(proposed, tasks, found, mapstate=None):
    """The cards of proposed tasks, as /review and an epic page show them: the depends-chain groups
    first, each under its header, then the independent tasks.
    Invariant: one call per page, because the group headers have fixed ids."""
    h, mapstate, store = [], mapstate or review_map(), load_restatements()
    groups, alone = review_groups(proposed, tasks)
    for g in groups:
        h.append(group_header(g, tasks))
        h.extend(review_card(t, tasks, found[t["id"]], mapstate, store) for t in g)
    if alone:
        if groups:
            h.append("<h3 class=ghead id=g-independent>Independent</h3>")
        h.extend(review_card(t, tasks, found[t["id"]], mapstate, store) for t in alone)
    return h


def findings_block(proposed, tasks, flagged):
    """The Findings section: one entry per flagged task, each linked to its card on the same page."""
    b = [f"<h2 id=findings>Findings ({sum(map(len, flagged.values()))})</h2>"]
    if not flagged:
        return b + ["<p class=muted>none</p>"]
    b.append("<p class=muted>Computed from the task files and the main checkout, now. Leads, not verdicts.</p>")
    for t in proposed:
        if t["id"] in flagged:
            b.append(f'<div class=finding id="find-{esc(t["id"])}"><a href="#{esc(t["id"])}">{esc(t["id"])}</a> '
                     f'{esc(t.get("title"))}<ul>' + "".join(f"<li>{link_ids(esc(f), tasks)}</li>" for f in flagged[t["id"]])
                     + "</ul></div>")
    return b


def approve_block(proposed, tasks, flagged):
    """The Approve section: the `ergon approve` commands to copy. A task with options and no choice
    is left out of them and listed under "Choose first"."""
    all_ids = [t["id"] for t in proposed if TASK_ID.fullmatch(t["id"])]  # only IDs go in a command to copy
    first = [i for i in all_ids if needs_choice(tasks[i])]
    ids = [i for i in all_ids if i not in first]  # options with no choice yet wait on `ergon choose`
    clean = [i for i in ids if i not in flagged]
    b = ["<h2>Approve</h2><p class=muted>This page approves nothing. From your own terminal:</p>"
         + (f"<code class=cmd>{esc('ergon approve ' + ' '.join(ids))}</code>" if ids
            else "<p class=muted>nothing to approve yet</p>")]
    if first:
        b.append("<p class=muted>Choose first (choosing approves): " + link_ids(esc(", ".join(first)), tasks) + "</p>")
    if flagged and clean:
        b.append(f"<p class=muted>Only those without findings:</p><code class=cmd>{esc('ergon approve ' + ' '.join(clean))}</code>")
    return b


def epic_proposed(eid, tasks):
    """The blocks of epic eid's proposed tasks for its page: cards, Findings and Approve. '' with none.
    The quiz on them is epic_quiz's."""
    proposed = sorted((t for t in tasks.values() if t["status"] == "proposed" and t.get("epic") == eid), key=tier_key)
    if not proposed:
        return ""
    found = {t["id"]: findings(t, tasks) for t in proposed}
    flagged = {i: f for i, f in found.items() if f}
    return "".join([f"<h2>Proposed tasks ({len(proposed)})</h2>", *task_cards(proposed, tasks, found),
                    *findings_block(proposed, tasks, flagged), *approve_block(proposed, tasks, flagged)])


def epic_task_links(owned, epics):
    """One line per epic that has proposed tasks, linking to its page with the count. /review shows
    no epic's tasks, so these lines say where they wait."""
    return ["<h2 id=in-epics>Proposed tasks in epics</h2>",
            "<p class=muted>Read and approve these on the epic's page.</p>"] + [
        epic_head("ehead", "e", k, len(ts), epics) for k, ts in by_epic(owned)]


def review_page(nonce):
    tasks, epics = _tasks.load(_config.ITEMS), _tasks.load(_config.EPICS)
    briefs = epic_briefs(epics)
    everything = sorted((t for t in tasks.values() if t["status"] == "proposed"), key=tier_key)
    owned = [t for t in everything if t.get("epic")]  # shown on their epic's page, not here
    proposed = [t for t in everything if not t.get("epic")]
    b = [f'<div class=top><a href="/">← board</a><span class=crumb>{esc(_config.HOME.name)} · review · read-only</span></div>',
         f"<h1>Proposed tasks ({len(proposed)})</h1>"]
    if briefs:
        b.extend(epic_cards(briefs))
    if owned:
        b.extend(epic_task_links(owned, epics))
    if not proposed:
        if not briefs and not owned:
            b.append("<p class=muted>Nothing is waiting for approval.</p>")
        return page("ergon · review", "".join(b), nonce)
    found = {t["id"]: findings(t, tasks) for t in proposed}
    flagged = {i: f for i, f in found.items() if f}

    by_tier = {tier: [t for t in proposed if t.get("tier") == tier] for tier in _tasks.TIERS}
    other = [t for t in proposed if t.get("tier") not in _tasks.TIERS]
    met = [t for t in proposed if _tasks.deps_done(t, tasks)]
    b.append('<h2>Summary</h2><div class=counts>')
    for tier, ts in list(by_tier.items()) + ([("other", other)] if other else []):
        if ts:
            b.append(f'<span class=count><b>{len(ts)}</b>{esc(tier)}</span>')
    b.append("</div>")
    b.append(f"<p>{len(met)} of {len(proposed)} have every dependency done; "
             f"{len(flagged)} have findings ({sum(map(len, flagged.values()))} in all).</p>")

    ranked = sorted((t for t in proposed if prio_score(t, tasks) is not None), key=lambda t: prio_key(t, tasks))
    if ranked:
        b.append('<h2 id=priority>Priority</h2><p class=muted>In the order dispatch would take them once '
                 'approved: score = (cod + 60 × tasks it unblocks) ÷ tier size.</p>'
                 + priority_table(ranked, tasks, anchor=True) + grade_line())

    mapstate = review_map()
    cmap = mapstate[0]
    b.append(f'<h2>Dependency map</h2><div class=mapwrap>{dep_map(proposed, tasks, flagged, cmap=cmap)}</div>'
             '<p class=legend>A box links to its card; <b>!</b> marks findings; an arrow '
             'points from a dependency to the task that waits on it. A task of an epic can show as a '
             'dependency: its box links to its task page.'
             + (' A box\'s third line names the concept-map components its touches fall '
                'in; hover it for the full list.' if cmap else "") + '</p>')

    b.append("<h2>Tasks</h2>")
    b.extend(task_cards(proposed, tasks, found, mapstate))
    b.extend(findings_block(proposed, tasks, flagged))
    b.append("<h2>Quiz</h2>" + quiz_html(tasks, lambda t: not t.get("epic")))
    b.extend(approve_block(proposed, tasks, flagged))
    return page("ergon · review", "".join(b), nonce, script=True)


def metrics_page(query, nonce):
    tasks, epics = _tasks.load(_config.ITEMS), _tasks.load(_config.EPICS)
    q = urllib.parse.parse_qs(query)
    one = lambda k, ok: next((v for v in q.get(k, []) if ok(v)), None)
    date = lambda v: re.fullmatch(r"\d{4}-\d{2}-\d{2}", v)
    f = {"epic": one("epic", lambda v: v in epics), "since": one("since", date), "until": one("until", date),
         "epics": sorted(epics)}
    rows = _history.read()
    m = _metrics.compute(tasks, rows, _config.RUNS, f["since"], f["until"], f["epic"], summary, worktree_of)
    head = f'<div class=top><span class=crumb>{esc(_config.HOME.name)}</span></div>'
    return page("ergon · metrics", head + _metrics.render(m, esc, f), nonce)


# ---------- HTTP ----------

def csp(nonce=None):
    if nonce is None:
        return "default-src 'none'; frame-ancestors 'none'; sandbox"
    return (f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
            "connect-src 'self'; img-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "ergon"
    sys_version = ""

    def __getattr__(self, name):
        # BaseHTTPRequestHandler looks up do_<METHOD>: every method we don't define is a 405,
        # not the 501 it would otherwise send.
        if name.startswith("do_"):
            return self._not_allowed
        raise AttributeError(name)

    def _not_allowed(self):
        self.close_connection = True  # the request body, if any, is never read
        self._send(405, b"405: ergon serve is read-only (GET and HEAD only)\n", "text/plain; charset=utf-8",
                   head=False, extra={"Allow": "GET, HEAD", "Connection": "close"})

    def do_GET(self):
        self._route(head=False)

    def do_HEAD(self):
        self._route(head=True)

    def _send(self, code, data, ctype, head, nonce=None, extra=None, length=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data) if length is None else length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", csp(nonce))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if not head and data:
            self.wfile.write(data)

    def _text(self, code, msg, head):
        self._send(code, (msg + "\n").encode(), "text/plain; charset=utf-8", head)

    def _route(self, head):
        try:
            if not host_ok(self.headers.get("Host")):
                return self._text(403, "403: open this board by IP address or localhost, not a host name", head)
            raw, _, query = self.path.split("#", 1)[0].partition("?")
            if not raw.startswith("/"):
                return self._text(404, "404: not found", head)
            path = urllib.parse.unquote(raw)
            nonce = secrets.token_urlsafe(16)
            if path == "/":
                return self._send(200, board_page(nonce, query).encode(), "text/html; charset=utf-8", head, nonce)
            if path == "/review":
                return self._send(200, review_page(nonce).encode(), "text/html; charset=utf-8", head, nonce)
            if path == "/metrics":
                return self._send(200, metrics_page(query, nonce).encode(), "text/html; charset=utf-8", head, nonce)
            if path == "/live.json":
                tasks, rows = _tasks.load(_config.ITEMS), _history.read()
                keep = label_filter(tasks, query)[0]  # T-730: the same ?label= limit as the board's Live table
                data = {"now_ts": time.time(), "counts": counts(tasks),
                        "doing": [x for x in live(tasks, rows) if keep(tasks[x["id"]])],
                        "dispatch": _tasks.dispatch_view(rows=rows)}
                return self._send(200, json.dumps(data).encode(), "application/json", head)
            m = re.fullmatch(r"/e/(E-\d{3,})", path)
            if m:
                body = epic_page(m[1], nonce)
                if body is None:
                    return self._text(404, f"404: no epic {m[1]}", head)
                return self._send(200, body.encode(), "text/html; charset=utf-8", head, nonce)
            m = re.fullmatch(r"/t/(T-\d{3,})", path)
            if m:
                body = task_page(m[1], nonce)
                if body is None:
                    return self._text(404, f"404: no task {m[1]}", head)
                return self._send(200, body.encode(), "text/html; charset=utf-8", head, nonce)
            m = re.fullmatch(r"/runs/([^/]+)", path)
            if m:
                return self._log(m[1], head)
            m = re.fullmatch(r"/runs/(breakdown|T-\d{3,}-evidence)/([^/]+)", path)
            if m:
                return self._log(m[2], head, m[1])
            return self._text(404, "404: not found", head)
        except (Exception, SystemExit) as err:  # noqa: BLE001 - a bad task file is a 500, not a dead thread
            print(f"ergon serve: {self.path}: {err!r}", file=sys.stderr)
            try:
                self._text(500, "500: couldn't read the task state; the server log says why", head)
            except OSError:
                pass

    def _log(self, name, head, sub=None):
        """A file directly inside <state>/runs/ (or its <ID>-evidence/ directory), by bare name;
        404 for anything else. Evidence images get their image type, the rest is plain text."""
        runs = _config.RUNS.resolve()
        if sub:
            runs = (runs / sub).resolve()
            if runs.parent != _config.RUNS.resolve():
                return self._text(404, "404: not found", head)
        if not LOG_NAME.fullmatch(name):
            return self._text(404, "404: not found", head)
        p = (runs / name).resolve()
        if p.parent != runs or not p.is_file():
            return self._text(404, "404: not found", head)
        try:
            f = open(p, "rb")
        except OSError:
            return self._text(404, "404: not found", head)
        with f:
            size = os.fstat(f.fileno()).st_size
            ctype = (IMAGE_TYPES.get(p.suffix.lower()) if sub else None) or "text/plain; charset=utf-8"
            self._send(200, b"", ctype, True, length=size)
            if not head:
                shutil.copyfileobj(f, self.wfile)


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True


def make_server(bind, port):
    family = socket.AF_INET6 if ":" in bind else socket.AF_INET
    cls = type("BoundServer", (Server,), {"address_family": family})
    return cls((bind, port), Handler)


def answers(bind, port):
    """Does something already accept connections where this board would be opened? Binding alone
    doesn't tell everywhere: on macOS a listener on 0.0.0.0:4300 doesn't stop a bind to
    127.0.0.1:4300 (or the reverse), and the two would share one URL."""
    host = {"0.0.0.0": "127.0.0.1", "::": "::1", "": "127.0.0.1"}.get(bind, bind)
    try:
        socket.create_connection((host, port), timeout=0.5).close()
        return True
    except OSError:
        return False


def first_free(bind):
    """A server on the first free port from DEFAULT_PORT up. Only "in use" moves on to the next
    port; any other error (a bad --bind, say) is the caller's to report."""
    for port in range(DEFAULT_PORT, DEFAULT_PORT + PORT_TRIES):
        if answers(bind, port):
            continue
        try:
            return make_server(bind, port)
        except OSError as err:
            if err.errno != errno.EADDRINUSE:
                raise
    raise OSError(errno.EADDRINUSE, f"ports {DEFAULT_PORT} to {DEFAULT_PORT + PORT_TRIES - 1} are all in use; pass --port")


def serve(args):
    bind = args.bind
    if not is_loopback(bind):
        print(WARNING.format(bind=bind), file=sys.stderr, flush=True)
    try:
        srv = first_free(bind) if args.port is None else make_server(bind, args.port)
    except OSError as err:
        raise SystemExit(f"ergon serve: can't listen on {bind}:{DEFAULT_PORT if args.port is None else args.port}: {err}")
    host, port = srv.server_address[:2]
    shown = f"[{host}]" if ":" in host else host
    print(f"ergon serve: http://{shown}:{port}/  ({_config.HOME.name}, read-only; Ctrl-C to stop)", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
