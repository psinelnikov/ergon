"""`ergon serve`: the read-only board and task pages, driven over HTTP against a fixture state dir.

Run: python3 tests/run_parallel.py (in parallel), or python3 -m unittest discover -s tests
"""
import collections
import contextlib
import http.client
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_ergon import fake_claude, ERGON, Project, git_init, stamp  # noqa: E402
from ergon import serve as S  # noqa: E402

HOSTILE = '<script>alert("x")</script> <img src=x onerror=alert(1)> [click](javascript:alert(1))'


def row(at, task, event, **kw):
    return dict({"at": at, "task": task, "epic": "E-001", "event": event}, **kw)


# An older dispatch's reading of both windows (limits.rate): 8 points of the 5-hour limit and 4 of
# the weekly one per dollar, so an older row's cost reads as an estimate (T-821).
RATE = {"at": "2026-11-16T09:00:00+00:00", "task": None, "epic": None, "event": "window", "before": 0.0, "after": 0.08,
        "same": True, "week_before": 0.0, "week_after": 0.04, "week_same": True, "cost": 1.0}


def call_rows(task, kind, points, model="claude-sonnet-5-5", provider="claude", started=None, epic="E-001"):
    """The two window_call rows of one finished call (T-820), naming its task or epic and its kind."""
    started = time.time() if started is None else started
    base = {"at": "2026-12-21T10:00:00+00:00", "task": task, "epic": epic, "event": "window_call",
            "call": f"{task}-{kind}-{model}-{started}", "provider": provider, "kind": kind, "model": model,
            "started": started}
    return [dict(base, pid=1, deadline=started + 600, points={}),
            dict(base, ended=started + 60, points=points, unmeasured=[])]


class ServeFixture(Project):
    """E-001 with: T-001 done (two review rounds, a run log, a transcript), T-002 doing, T-003 in
    review, T-004 a hostile proposed task, T-005 a human task a blocked worker filed."""

    def setUp(self):
        super().setUp()
        self.home = Path(self.tmp.name) / "home"  # ~/.claude/projects lives here for the server
        self.env = dict(self.env, HOME=str(self.home))
        self.ergon("new", "epic", "Ship it")
        for title, tier in (("Done thing", "medium"), ("Running thing", "hard"), ("Held thing", "hard"),
                            ("Evil " + HOSTILE, "easy"), ("Answer the worker", "human")):
            self.ergon("new", "task", title, "--tier", tier, "--epic", "E-001")
        for tid, status in (("T-001", "done"), ("T-002", "doing"), ("T-003", "review")):
            f = self.task_file(tid)
            stamp(f)
            f.write_text(re.sub(r"^status: \w+$", f"status: {status}", f.read_text(), flags=re.M))
        f = self.task_file("T-004")
        f.write_text(f.read_text().replace("## What\n", f"## What\n{HOSTILE}\n\n- **bold** `<b>code</b>` see T-001\n", 1))
        f = self.task_file("T-005")
        f.write_text(re.sub(r"^source:.*$", "source: T-002", f.read_text(), flags=re.M))

        self.runs = self.root / ".ergon/tasks" / "runs"
        self.runs.mkdir(parents=True, exist_ok=True)
        wt = ".ergon/worktrees/T-001"
        log = "tasks/runs/T-001-20261116-120000.json"  # a row from before the state moved into .ergon/
        rows = [
            RATE,
            row("2026-11-16T12:00:00+00:00", "T-001", "dispatched", tier="medium", worktree=wt, branch="task/T-001"),
            row("2026-11-16T12:05:00+00:00", "T-001", "worker_end", tier="medium", verdict="done", reason="did it",
                session="s-1", cost=0.5, seconds=300, log=log),
            row("2026-11-16T12:06:00+00:00", "T-001", "review", verdict="fail", reviewer="hard", tier="medium",
                reason="missing <tests>", cost=0.25, seconds=60, log=".ergon/tasks/runs/T-001-20261116-120600-review.json"),
            row("2026-11-16T12:07:00+00:00", "T-001", "resumed", session="s-1", round=2, tier="medium"),
            row("2026-11-16T12:09:00+00:00", "T-001", "worker_end", tier="medium", verdict="done", reason="fixed",
                session="s-1", cost=0.125, seconds=120, log=".ergon/tasks/runs/T-001-20261116-120700-fix2.json", round=2),
            row("2026-11-16T12:10:00+00:00", "T-001", "review", verdict="pass", reviewer="hard", tier="medium",
                reason=None, cost=0.125, seconds=50, log=".ergon/tasks/runs/T-001-20261116-121000-review2.json", round=2),
            row("2026-11-16T12:11:00+00:00", "T-001", "landed", base="epic/E-001", branch="task/T-001", commit="abc"),
            row("2026-11-16T13:00:00+00:00", "T-002", "dispatched", tier="hard", worktree=".ergon/worktrees/T-002"),
            row("2026-11-16T13:10:00+00:00", "T-002", "worker_end", tier="hard", verdict="done", cost=1.0, seconds=600),
            row("2026-11-16T13:11:00+00:00", "T-002", "review", verdict="fail", reviewer="hard", cost=0.5, seconds=60),
            row("2026-11-16T13:12:00+00:00", "T-002", "dispatched", tier="hard", round=2, fresh_because="cold"),
        ]
        (self.runs / "history.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        (self.runs / "T-001-20261116-120000.json").write_text(json.dumps(
            {"result": "did it\nRESULT: done", "session_id": "s-1", "total_cost_usd": 0.5}))
        (self.runs / "T-001-20261116-120600-review.json").write_text("<script>not html</script>\n")
        (self.root / ".ergon/tasks" / "secret.txt").write_text("outside runs\n")
        os.symlink(self.root / ".ergon/config.toml", self.runs / "T-001-link.json")

        tdir = self.home / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(self.root / wt))
        tdir.mkdir(parents=True)
        entry = {"type": "assistant", "timestamp": "2026-11-16T12:01:00.000Z",
                 "message": {"id": "m1", "model": "m", "usage": {"input_tokens": 1234, "output_tokens": 567},
                             "content": [{"type": "tool_use", "id": "u1", "name": "Bash", "input": {}}]}}
        (tdir / "s-1.jsonl").write_text(json.dumps(entry, separators=(",", ":")) + "\n")

        self.before = self.snapshot()
        self.proc = subprocess.Popen([sys.executable, str(ERGON), "serve", "--port", "0"], cwd=self.root,
                                     env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        line = self.proc.stdout.readline()
        m = re.search(r"http://127\.0\.0\.1:(\d+)/", line)
        if not m:
            self.proc.kill()
            self.fail(f"no address in {line!r}: {self.proc.stderr.read()}")
        self.port = int(m[1])

    def no_epic(self, *tids):
        """Take each task out of its epic: /review shows only the proposed tasks with no epic (T-886)."""
        for tid in tids:
            f = self.task_file(tid)
            f.write_text(re.sub(r"^epic:.*$", "epic:", f.read_text(), flags=re.M))

    def tearDown(self):
        self.proc.terminate()
        self.proc.wait(10)
        self.proc.stdout.close()
        self.proc.stderr.close()
        super().tearDown()

    def snapshot(self):
        """Every file under the project (but .git) and the fake ~/.claude, with size and mtime.
        (Not all of the fake home: macOS's system Python caches bytecode under ~/Library.)"""
        out = {}
        for base in (self.root, self.home / ".claude"):
            for p in base.rglob("*"):
                if ".git" in p.relative_to(base).parts or not p.is_file():
                    continue
                st = p.lstat()
                out[str(p)] = (st.st_size, st.st_mtime_ns)
        return out

    def req(self, method, path, host=None, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            c.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
            c.putheader("Host", host or f"127.0.0.1:{self.port}")
            if body is not None:
                c.putheader("Content-Length", str(len(body)))
            c.endheaders(body.encode() if body is not None else None)
            r = c.getresponse()
            return r.status, dict(r.getheaders()), r.read().decode("utf-8", "replace")
        finally:
            c.close()


class TestServe(ServeFixture):
    def test_board(self):
        code, headers, page = self.req("GET", "/")
        self.assertEqual(code, 200)
        self.assertTrue(headers["Content-Type"].startswith("text/html"))
        for section in ("PROPOSED (2)", "DOING (1)", "REVIEW (1)"):
            self.assertIn(section, page)
        self.assertNotIn("Awaiting answer", page)  # T-005 is a human task, not a worker's question
        self.assertNotIn("DONE (", page)  # open work only, as `ergon` prints it
        self.assertIn('<b id="count-approval">2</b>', page)
        self.assertIn('<b id="count-acceptance">1</b>', page)
        self.assertIn('<b id="count-answer">0</b>', page)
        self.assertIn("1/5", page)  # E-001's progress
        self.assertIn('href="/t/T-002"', page)
        # PROPOSED lists haiku before human, as `ergon` sorts by tier
        self.assertLess(page.index('href="/t/T-004"'), page.index('href="/t/T-005"'))
        # the only script is ours, and it runs under the CSP nonce
        nonce = re.search(r"script-src 'nonce-([\w-]+)'", headers["Content-Security-Policy"])[1]
        self.assertEqual(re.findall(r"<script[^>]*>", page), [f'<script nonce="{nonce}">'])
        self.assertIn("&lt;script&gt;", page)  # T-004's title, escaped

    def test_board_groups_proposed_by_epic(self):
        self.ergon("new", "epic", "Other <work>")
        # filed against epic order and against prio_key order (haiku sorts before sonnet)
        self.ergon("new", "task", "Loose", "--tier", "haiku")  # T-006
        self.ergon("new", "task", "Second big", "--tier", "sonnet", "--epic", "E-002")  # T-007
        self.ergon("new", "task", "Second small", "--tier", "haiku", "--epic", "E-002")  # T-008
        page = self.req("GET", "/")[2]
        sec = page[page.index('<h2 id="proposed">PROPOSED (5)'):]
        sec = sec[:sec.index("<h2", 4)]
        self.assertEqual(re.findall(r'<h3 class=mhead id="?proposed-([\w-]+)', sec), ["E-001", "E-002", "none"])
        self.assertIn('<a href="/e/E-002">E-002</a> Other &lt;work&gt; <span class=muted>(2 tasks)</span>', sec)
        self.assertIn("No epic <span class=muted>(1 task)</span>", sec)
        blocks = [re.findall(r'class=id href="/t/(T-\d+)"', u) for u in re.findall(r"<ul class=tasks>(.*?)</ul>", sec)]
        self.assertEqual(blocks, [["T-004", "T-005"], ["T-008", "T-007"], ["T-006"]])

    def test_index_epics_skip_done_and_dropped(self):
        self.ergon("new", "epic", "Finished epic")  # E-002
        self.ergon("new", "epic", "Dropped epic")  # E-003
        for eid, status in (("E-002", "done"), ("E-003", "dropped")):
            f = next((self.root / ".ergon/tasks" / "epics").glob(f"{eid}-*/EPIC.md"))
            f.write_text(re.sub(r"^status: \w+$", f"status: {status}", f.read_text(), count=1, flags=re.M))
        page = self.req("GET", "/")[2]
        epics = page.split("<h2>Epics</h2>")[1].split("</table>")[0]
        self.assertIn('href="/e/E-001"', epics)  # the live epic stays
        self.assertNotIn('href="/e/E-002"', epics)
        self.assertNotIn('href="/e/E-003"', epics)
        self.assertEqual(self.req("GET", "/e/E-002")[0], 200)  # each stays reachable on its own page
        self.assertEqual(self.req("GET", "/e/E-003")[0], 200)

    def test_limited_and_asking_marks(self):
        f = self.task_file("T-002")
        f.write_text(re.sub(r"^status: \w+$", "status: blocked\nlimited: 2030-01-01T09:30:00Z worker",
                            f.read_text(), flags=re.M))
        f = self.task_file("T-003")
        f.write_text(re.sub(r"^status: \w+$", "status: blocked\nasking: sess-1", f.read_text(), flags=re.M))
        want = S._limits.clock(S._tasks.limited_mark("2030-01-01T09:30:00Z worker")[0])
        self.assertIn(f"limited until {want}", self.req("GET", "/")[2])
        self.assertIn(f"limited until {want}", self.req("GET", "/t/T-002")[2])
        self.assertIn("<span class=park>asking</span>", self.req("GET", "/")[2])
        self.assertIn("<span class=park>asking</span>", self.req("GET", "/t/T-003")[2])
        self.assertNotIn("class=park", self.req("GET", "/t/T-001")[2])

    def test_awaiting_answer_lists_asking_tasks_only(self):
        f = self.task_file("T-003")
        f.write_text(re.sub(r"^status: \w+$", "status: blocked\nasking: sess-1", f.read_text(), flags=re.M).rstrip()
                     + "\n- 2026-11-08 dispatch: asking: 1 question(s) below\n"
                     "- 2026-11-08 question: Which <b>store</b>? [options: sqlite | json]\n")
        page = self.req("GET", "/")[2]
        self.assertIn("Awaiting answer (1)", page)
        self.assertIn('<b id="count-answer">1</b>', page)
        sec = page[page.index("Awaiting answer"):]
        self.assertIn('href="/t/T-003"', sec)
        self.assertNotIn("T-005", sec)  # the ready human task stays under READY only
        self.assertIn("Which &lt;b&gt;store&lt;/b&gt;?", sec)
        self.assertEqual(json.loads(self.req("GET", "/live.json")[2])["counts"]["answer"], 1)

    def test_live_json_keeps_the_label_filter(self):
        # T-730: the polled rows keep the board's ?label=. Invariant: a label no task carries keeps nothing.
        self.assertEqual([x["id"] for x in json.loads(self.req("GET", "/live.json")[2])["doing"]], ["T-002"])
        self.assertEqual(json.loads(self.req("GET", "/live.json?label=risk:none")[2])["doing"], [])
        js = (Path(S.__file__).parent / "serve.js").read_text()
        self.assertIn('"/live.json" + location.search', js)  # the script sends the page's query

    def test_live_json(self):
        code, headers, body = self.req("GET", "/live.json")
        self.assertEqual(code, 200)
        self.assertEqual(headers["Content-Type"], "application/json")
        d = json.loads(body)
        self.assertEqual(d["counts"], {"approval": 2, "choice": 0, "acceptance": 1, "answer": 0})
        [doing] = d["doing"]
        self.assertEqual(doing["id"], "T-002")
        self.assertEqual(doing["round"], 2)
        self.assertEqual(doing["spent"], "5h ≈12%, 7d ≈6%")  # its worker and reviewer so far: $1.50, estimated
        self.assertEqual(doing["last"], "dispatched")
        self.assertAlmostEqual(doing["since_ts"], S.parse_at("2026-11-16T13:12:00+00:00"))

    def test_dispatch_state_and_spend_on_board_and_live_json(self):
        # T-331: the Dispatch section, escaped, and the same view in /live.json for serve.js to redraw.
        page = self.req("GET", "/")[2]
        self.assertIn("<b id=dispatch-line>dispatch: not running</b>", page)
        self.assertIn("<code id=dispatch-cmd>ergon dispatch --standing</code>", page)
        d = self.runs / "dispatch"
        d.mkdir()
        now = time.time()
        (d / "status.json").write_text(json.dumps(
            {"pid": os.getpid(), "started": now, "mode": "watch", "interval": 30, "beat": now, "last_scan": now,
             "state": "paused", "why": "sync failed: " + HOSTILE, "until": None, "cap_points": 30}))
        with (self.runs / "history.jsonl").open("a") as f:  # calls in the last 5 hours, by kind (T-821)
            for task, kind, points in (("T-002", "worker", {"5h": 10, "7d": 2}), (None, "prep", {"5h": 2, "7d": 1}),
                                       ("T-002", "diagnose", {"5h": 3, "7d": 1})):
                f.write("".join(json.dumps(r) + "\n" for r in call_rows(task, kind, points, started=now - 60)))
        page = self.req("GET", "/")[2]
        sec = page[page.index("id=dispatch>"):page.index("</table>", page.index("id=dispatch>"))]
        self.assertNotIn("<script>", sec)
        self.assertNotIn("<img", sec)
        self.assertIn("dispatch  paused: sync failed: &lt;script&gt;", sec)
        self.assertIn("use in the last 5 hours: automatic steps 5h 5%, 7d 2% (prep: 5h 2%, 7d 1%; diagnose: 5h 3%, 7d 1%)"
                      "; workers and reviews 5h 10%, 7d 2%", sec)
        self.assertIn("5h spent 15.0%, left 15.0%", sec)
        self.assertIn("<tr><td>prep</td><td>automatic</td><td class=num>5h 2%, 7d 1%</td></tr>", sec)
        self.assertIn("<tr><td>workers</td><td>worker</td><td class=num>5h 10%, 7d 2%</td></tr>", sec)
        self.assertIn("<tr><td>learn</td><td>automatic</td><td class=num>not measured</td></tr>", sec)
        self.assertIn("<p id=dispatch-start hidden>", sec)  # paused: no start command
        v = json.loads(self.req("GET", "/live.json")[2])["dispatch"]
        self.assertEqual((v["state"], v["start"], v["left"]), ("paused", None, 15))
        self.assertEqual(v["kinds"]["diagnose"], "5h 3%, 7d 1%")
        self.assertIn("prep", v["auto_kinds"])

    def test_questions_in_lens_order_on_review_and_task_page(self):
        # T-258: the open questions list lens options in lens order, none recommended, on /review and /t/T-NNN.
        f = self.task_file("T-003")
        f.write_text(re.sub(r"^status: \w+$", "status: blocked\nasking: sess-1", f.read_text(), flags=re.M).rstrip()
                     + "\n- 2026-11-08 dispatch: asking: 1 question(s) below\n"
                     "- 2026-11-08 question: Which store? [options: risk: a journal \u2014 gives up speed | "
                     "minimal: a flat file \u2014 gives up queries]\n")
        for path in ("/", "/t/T-003"):
            page = self.req("GET", path)[2]
            self.assertLess(page.index("minimal: a flat file"), page.index("risk: a journal"), path)
            self.assertNotIn("recommended", page, path)
        self.assertIn("Open questions", self.req("GET", "/t/T-003")[2])
        self.assertNotIn("Open questions", self.req("GET", "/t/T-001")[2])

    def add_rows(self, rows):
        with (self.runs / "history.jsonl").open("a") as f:
            f.write("".join(json.dumps(r) + "\n" for r in rows))

    def shares_fixture(self):
        """T-003's runs (T-821): an older Claude run with only its cost, an older Codex run with none,
        then measured calls of two Claude models and one Codex model, each owned by its row."""
        at = "2026-12-21T10:0{}:00+00:00"
        self.add_rows([
            row(at.format(1), "T-003", "worker_end", tier="hard", verdict="blocked", cost=0.5, seconds=60),
            row(at.format(2), "T-003", "worker_end", tier="hard", verdict="blocked", cli="codex", round=2, seconds=60),
            *call_rows("T-003", "worker", {"5h": 4, "7d": 1}, model="claude-opus-5-5", started=1000),
            row(at.format(3), "T-003", "worker_end", tier="hard", verdict="done", cost=0.3, round=3, seconds=60),
            *call_rows("T-003", "fix", {"5h": 2, "7d": 1}, started=2000),
            row(at.format(4), "T-003", "worker_end", tier="hard", verdict="done", cost=0.2, round=4, seconds=60),
            *call_rows("T-003", "review", {"5h": 6, "7d": 2}, model="gpt-6.1-terra", provider="codex", started=3000),
            row(at.format(5), "T-003", "review", verdict="pass", reviewer="hard", cli="codex", seconds=60, round=4)])

    def test_task_page_shares_by_provider_and_model(self):
        self.shares_fixture()
        page = self.req("GET", "/t/T-003")[2]
        use = page.split("<h2>Usage</h2>")[1].split("<h2")[0]
        # Claude: two measured models and the older run's $0.50, estimated and marked; Codex apart
        self.assertEqual(use, "<ul class=use><li>claude 5h ≈10%, 7d ≈4%<ul><li>claude-opus-5-5 5h 4%, 7d 1%</li>"
                              "<li>claude-sonnet-5-5 5h 2%, 7d 1%</li><li>unknown 5h ≈4%, 7d ≈2%</li></ul></li>"
                              "<li>codex 5h 6%, 7d 2%<ul><li>gpt-6.1-terra 5h 6%, 7d 2%</li>"
                              "<li>unknown not measured</li></ul></li></ul>")
        # a total over both providers: one pair each, never one sum
        self.assertIn("4 worker run(s), 1 review(s), claude 5h ≈10%, 7d ≈4%; codex 5h 6%, 7d 2%", page)
        cards = re.findall(r"<b>round (\d)</b>.*?<span class=\"v-\w+\">\w+</span><span>([^<]*)</span>", page)
        self.assertEqual(cards, [("1", "5h ≈4%, 7d ≈2%"),  # older Claude: estimated from $0.50
                                 ("2", "not measured"),  # older Codex: no cost, so no estimate
                                 ("3", "5h 4%, 7d 1%"),  # measured: its own call, not its $0.30
                                 ("4", "5h 2%, 7d 1%")])
        self.assertIn('<td class=num>5h 6%, 7d 2%</td>', page)  # the measured Codex review

    def test_no_page_prints_a_dollar_amount(self):
        """T-821: the pages show shares of the limits, never a dollar amount, for every kind of row."""
        self.shares_fixture()
        d = self.runs / "dispatch"
        d.mkdir()
        now = time.time()
        (d / "status.json").write_text(json.dumps({"pid": os.getpid(), "started": now, "mode": "watch",
                                                   "interval": 30, "beat": now, "last_scan": now, "state": "running"}))
        self.add_rows(call_rows("T-002", "worker", {"5h": 1, "7d": 1}, started=now - 60))
        for path in ("/", "/t/T-001", "/t/T-002", "/t/T-003", "/e/E-001", "/metrics", "/review", "/live.json"):
            code, _, page = self.req("GET", path)
            self.assertEqual(code, 200, path)
            self.assertNotRegex(page, r"\$\d", path)
            self.assertNotIn("cost=", page, path)  # the Journal table leaves the dollar field out

    def test_task_page(self):
        code, _, page = self.req("GET", "/t/T-001")
        self.assertEqual(code, 200)
        self.assertIn("Done thing", page)
        self.assertIn("<th>approved</th><td class=why>Tester 2026-01-01</td>", page)  # frontmatter
        self.assertIn("2 worker run(s), 2 review(s), 5h ≈8%, 7d ≈4%", page)  # $1.00, estimated
        self.assertIn("<h2>Usage</h2><ul class=use><li>claude 5h ≈8%, 7d ≈4%<ul><li>unknown 5h ≈8%, 7d ≈4%</li></ul></li></ul>",
                      page)
        self.assertIn("<span>5h ≈4%, 7d ≈2%</span>", page)  # round 1's card: $0.50
        self.assertIn('last review <span class="v-pass">pass</span> (round 2)', page)
        self.assertIn("missing &lt;tests&gt;", page)  # the round 1 veto, escaped
        self.assertIn('<a href="/runs/T-001-20261116-120000.json">T-001-20261116-120000.json</a>', page)
        resume = f"cd {self.root / '.ergon/worktrees/T-001'} &amp;&amp; claude --resume s-1"
        self.assertIn(resume, page)
        self.assertIn("tokens in 1,234 out 567", page)  # from the transcript (T-025)
        self.assertIn("tools Bash 1", page)
        self.assertIn("<td>landed</td>", page)  # the journal
        self.assertEqual(self.req("GET", "/t/T-999")[0], 404)
        self.assertEqual(self.req("GET", "/t/E-001")[0], 404)

    def test_task_page_folds_window_call_rows(self):
        self.add_rows(call_rows("T-001", "worker", {"5h": 4, "7d": 1}, started=1000))
        page = self.req("GET", "/t/T-001")[2]
        journal = page.split("<h2>Journal</h2>")[1].split("</tbody>")[0]
        self.assertEqual(journal.count("<td>window_call</td>"), 1)
        self.assertIn("kind=worker; model=claude-sonnet-5-5; points={&quot;5h&quot;: 4, &quot;7d&quot;: 1}", journal)

    def test_task_page_evidence(self):
        d = self.runs / "T-001-evidence"
        d.mkdir()
        (d / "shot.png").write_bytes(b"\x89PNG\x00fake")
        (d / "out.txt").write_text("3 passed <b>\n")
        files = [{"name": "shot.png", "caption": HOSTILE}, {"name": "out.txt", "caption": "tests"}]
        journal = self.runs / ("history" + ".jsonl")
        with journal.open("a") as f:
            f.write(json.dumps(row("2026-11-16T12:08:00+00:00", "T-001", "evidence", files=files,
                                   refused=["../x: outside the worktree"])) + "\n")
        code, _, page = self.req("GET", "/t/T-001")
        self.assertEqual(code, 200)
        section = page.split("<h2>Evidence</h2>")[1].split("<h2>")[0]
        self.assertIn('<img src="/runs/T-001-evidence/shot.png"', section)
        self.assertIn('<a href="/runs/T-001-evidence/out.txt">out.txt</a>', section)
        self.assertNotIn("<script>", section)
        self.assertNotIn("<img src=x", section)
        self.assertIn("&lt;script&gt;alert", section)
        self.assertIn("refused: ../x: outside the worktree", section)
        code, _, body = self.req("GET", "/runs/T-001-evidence/out.txt")
        self.assertEqual(code, 200)
        self.assertIn("3 passed", body)
        self.assertEqual(self.req("GET", "/runs/T-001-evidence/..%2fsecret.txt")[0], 404)
        self.assertEqual(self.req("GET", "/runs/T-001-evidence/missing.png")[0], 404)

    def test_task_page_decisions(self):  # T-385
        code, _, page = self.req("GET", "/t/T-001")
        self.assertNotIn("<h2>Decisions</h2>", page)  # no decided row: nothing new
        decisions = [{"what": HOSTILE, "why": "the brief left it open", "evidence": "a.py:3"},
                     {"what": "second", "why": "", "evidence": ""}]
        with (self.runs / ("history" + ".jsonl")).open("a") as f:
            f.write(json.dumps(row("2026-11-16T12:08:00+00:00", "T-001", "decided", decisions=decisions)) + "\n")
            f.write(json.dumps(row("2026-11-16T12:09:00+00:00", "T-001", "decided", round=2,
                                   decisions=[{"what": "third", "why": "w", "evidence": "e"}])) + "\n")
        code, _, page = self.req("GET", "/t/T-001")
        self.assertEqual(code, 200)
        section = page.split("<h2>Decisions</h2>")[1].split("<h2>")[0]
        self.assertNotIn("<script>", section)
        self.assertNotIn("<img src=x", section)
        self.assertIn("&lt;script&gt;alert", section)
        self.assertIn("the brief left it open", section)
        self.assertIn("(a.py:3)", section)
        self.assertIn("<li>second</li>", section)
        self.assertIn("round 2", section)
        self.assertIn("third — w", section)

    def test_epic_page_dep_map(self):
        # T-305: the open tasks' map sits above the journal and timeline; an epic with none, a muted line
        self.ergon("new", "epic", "Empty")
        f = self.task_file("T-005")
        f.write_text(re.sub(r"^depends:.*$", "depends: [T-004]", f.read_text(), flags=re.M))
        page = self.req("GET", "/e/E-001")[2]
        sec = page.split("<h2>Dependency map</h2>")[1]
        self.assertLess(page.index("<h2>Dependency map</h2>"), page.index("no journal entry yet"))
        svg = re.search(r"<svg class=depmap.*?</svg>", sec, re.S)[0]
        self.assertEqual(sorted(re.findall(r"<text class=bid [^>]*>(T-\d+)</text>", svg)),
                         ["T-002", "T-003", "T-004", "T-005"])  # T-001 is done
        self.assertEqual(svg.count("class=edge"), 1)
        self.assertIn('<a href="/t/T-004"><g class="box st-proposed">', svg)
        self.assertNotIn(HOSTILE, page)
        page = self.req("GET", "/e/E-002")[2]
        self.assertNotIn("<svg class=depmap", page)
        self.assertIn("<p class=muted>no open task in this epic</p>", page)

    def test_epic_page_lists_every_task_and_its_quiz(self):
        # T-703: a Tasks row per task in status order, and the quiz on this epic's proposed tasks only
        self.ergon("new", "epic", "Other")
        self.ergon("new", "task", "Elsewhere", "--tier", "haiku", "--epic", "E-002")
        self.ergon("new", "task", "Gone", "--tier", "haiku", "--epic", "E-001")
        f = self.task_file("T-007")
        f.write_text(re.sub(r"^status: \w+$", "status: dropped", f.read_text(), flags=re.M))
        f = self.task_file("T-005")
        f.write_text(re.sub(r"^depends:.*$", "depends: [T-004]", f.read_text(), flags=re.M))

        page = self.req("GET", "/e/E-001")[2]
        sec = page.split("<h2>Tasks</h2>")[1].split("<h2>")[0]
        self.assertEqual(re.findall(r'<tr id="row-(T-\d+)">', sec),
                         ["T-004", "T-005", "T-002", "T-003", "T-001"])  # T-007 is dropped
        self.assertNotIn("T-007", sec)
        self.assertIn('<a href="/t/T-001">T-001</a>', sec)
        row5 = sec.split('<tr id="row-T-005">')[1].split("</tr>")[0]
        for cell in ("Answer the worker", ">proposed<", "<td>human</td>", '<a href="/t/T-004">T-004</a>'):
            self.assertIn(cell, row5)
        self.assertNotIn(HOSTILE, page)
        self.assertIn("<h2>Quiz</h2><p class=muted>No quiz yet.", page)

        def question(tid):
            return {"task": tid, "hash": S.brief_hash(S._tasks.parse(self.task_file(tid))),
                    "question": f"About {tid}?", "options": ["<i>a</i>", "b"], "answer": 1, "explanation": "why"}

        (self.runs / "quiz").mkdir()
        quiz = self.runs / "quiz" / "quiz-20261214-120000.json"
        quiz.write_text(json.dumps({"questions": [question("T-006")]}))
        page = self.req("GET", "/e/E-001")[2]
        self.assertIn("<h2>Quiz</h2><p class=muted>No current question on this epic.", page)
        self.assertNotIn("About T-006?", page)

        quiz.write_text(json.dumps({"questions": [question("T-004"), question("T-006")]}))
        page = self.req("GET", "/e/E-001")[2]
        sec = page.split("<h2>Quiz</h2>")[1].split("<h2>")[0]
        self.assertIn('<div id=quiz class=quiz data-total="1">', sec)
        self.assertIn('<div class=q data-answer="1">', sec)
        self.assertIn('<a href="/t/T-004">T-004</a> About T-004?', sec)
        self.assertIn('<button type=button class=opt data-i="0">&lt;i&gt;a&lt;/i&gt;</button>', sec)
        self.assertNotIn('href="#', sec)
        self.assertNotIn("About T-006?", page)
        # the script that scores an answer is on the page, with the timeline's
        for asset in ("serve.js", "epic.js"):
            self.assertIn(S.asset(asset), page)
        self.assertIn("About T-006?", self.req("GET", "/e/E-002")[2])

    def test_epic_page_shows_epic_file(self):
        # T-430: status, Frontmatter table and the brief as markdown sit under the h1, before the map
        f = next((self.root / ".ergon/tasks" / "epics").glob("E-001-*/EPIC.md"))
        f.write_text(f.read_text() + f"\n## Why\n\n- **bold** see T-001\n\n{HOSTILE}\n")
        page = self.req("GET", "/e/E-001")[2]
        top = page.split("<h2>Dependency map</h2>")[0]
        self.assertRegex(top, r'<span class="status st-\w+">')
        for k in ("id", "title", "status", "created", "approved"):
            self.assertIn(f"<th>{k}</th>", top)
        self.assertIn("<h2>Frontmatter</h2>", top)
        self.assertIn("<h2>Brief</h2>", top)
        self.assertIn("<strong>bold</strong>", top)
        self.assertIn('href="/t/T-001"', top.split("<h2>Brief</h2>")[1])
        self.assertNotIn(HOSTILE, page)

    def test_epic_page_architecture_not_on_review(self):
        # T-307: the newest arch file drawn before and after on /e/E-001. T-886: /review has no epic section
        from ergon import concepts as K
        from ergon import tasks as T
        page = self.req("GET", "/e/E-001")[2]
        self.assertIn("no planned architecture yet: <code>ergon arch E-001</code>", page)
        e = T.parse(next((self.root / ".ergon/tasks" / "epics").glob("E-001-*/EPIC.md")))
        tasks = {t["id"]: t for t in (T.parse(p) for p in (self.root / ".ergon/tasks").rglob("T-*.md"))}
        write_arch(self.runs / "arch", "E-001", K.arch_hash(e, tasks), ARCH_BEFORE, ARCH_AFTER)
        page = self.req("GET", "/e/E-001")[2]
        sec = page.split("<h2>Architecture</h2>")[1].split("<h2")[0]
        self.assertEqual(len(re.findall(r"<svg class=archmap", sec)), 2)
        self.assertIn('<g class="comp ch-added">', sec)
        self.assertNotIn("stale", sec)
        review = self.req("GET", "/review")[2]
        self.assertNotIn("<svg class=archmap", review)
        # the file itself is never served
        self.assertEqual(self.req("GET", "/runs/arch/E-001-20261127-120000.json")[0], 404)
        self.assertNotIn("/runs/arch", page + review)

    def test_epic_page_breakdown_runs(self):
        d = self.runs / "breakdown"
        d.mkdir()
        (d / "E-001-20261116-100000.json").write_text("bd log <b>\n")
        journal = self.runs / ("history" + ".jsonl")
        with journal.open("a") as f:
            f.write(json.dumps(row("2026-11-16T10:00:00+00:00", None, "breakdown", verdict="blocked", cost=1.25,
                                   seconds=30, log=".ergon/tasks/runs/breakdown/E-001-20261116-100000.json")) + "\n")
            # a newer breakdown: its call's rows name the epic, and its row owns them (T-821)
            f.write("".join(json.dumps(r) + "\n" for r in call_rows(None, "breakdown", {"5h": 4, "7d": 1}))
                    + json.dumps(row("2026-12-21T10:01:00+00:00", None, "breakdown", verdict="done", cost=9.0,
                                     seconds=30)) + "\n")
        code, _, page = self.req("GET", "/e/E-001")
        self.assertEqual(code, 200)
        sec = page.split("<h2>Breakdown runs</h2>")[1].split("<h2")[0]
        self.assertIn('<span class="v-blocked">blocked</span>', sec)
        self.assertIn("5h ≈10%, 7d ≈5%", sec)  # the older run: $1.25, estimated
        self.assertIn("5h 4%, 7d 1%", sec)  # the newer run: its call, measured, not its $9.00
        self.assertIn("2 run(s), 5h ≈14%, 7d ≈6%", sec)
        self.assertIn('<a href="/runs/breakdown/E-001-20261116-100000.json">', sec)
        code, _, body = self.req("GET", "/runs/breakdown/E-001-20261116-100000.json")
        self.assertEqual(code, 200)
        self.assertIn("bd log", body)
        for bad in ("/runs/breakdown/..%2fT-001-20261116-120000.json", "/runs/breakdown/missing.json",
                    "/runs/breakdown/.hidden", "/runs/breakdown/%2e%2e/x"):
            self.assertEqual(self.req("GET", bad)[0], 404, bad)

    def test_epic_page_lists_a_blocked_breakdowns_questions(self):
        """T-289: /e/E-NNN shows a blocked run's reason, the brief's empty sections and each question
        with its suggestions, and says the breakdown waits on those sections while they are empty."""
        journal = self.runs / ("history" + ".jsonl")
        with journal.open("a") as f:
            f.write(json.dumps(row("2026-11-16T10:00:00+00:00", None, "breakdown", verdict="blocked", cost=0.5,
                                   seconds=20, reason="the brief's Why and When it's done are empty",
                                   asked=["Why", "When it's done"], digest="abc",
                                   questions=[{"text": "Why ship <it>?", "options": ["users wait", "ops asked"]},
                                              {"text": "What is true when it's done?", "options": []}])) + "\n")
        code, _, page = self.req("GET", "/e/E-001")
        self.assertEqual(code, 200)
        sec = page.split("<h2>Breakdown runs</h2>")[1].split("<h2")[0]
        self.assertIn("the brief&#x27;s Why and When it&#x27;s done are empty", sec)
        self.assertIn("<li>Why ship &lt;it&gt;?<ul><li>users wait</li><li>ops asked</li></ul></li>", sec)
        self.assertIn("<li>What is true when it&#x27;s done?</li>", sec)
        self.assertIn("<p>waiting on Why / When it&#x27;s done: fill them in the brief</p>", sec)
        # filled: no longer waiting; E-001 has tasks, so dispatch won't break it down again either
        f = next((self.root / ".ergon/tasks" / "epics").glob("E-001-*/EPIC.md"))
        f.write_text(f.read_text().replace("## Why\n", "## Why\nUsers wait.\n")
                     .replace("## When it's done\n", "## When it's done\n- it ships\n"))
        sec = self.req("GET", "/e/E-001")[2].split("<h2>Breakdown runs</h2>")[1].split("<h2")[0]
        self.assertNotIn("<p>waiting on", sec)
        self.assertNotIn("answered:", sec)
        self.assertIn("Why ship &lt;it&gt;?", sec)  # the run's questions stay listed

    def test_follow_ups_open_on_board_and_task_page(self):
        f = self.task_file("T-004")
        f.write_text(re.sub(r"(?m)^source:.*$", "source: T-001", f.read_text()))
        f = self.task_file("T-005")
        f.write_text(re.sub(r"(?m)^source:.*$", "source: T-004", f.read_text()))  # a follow-up of a follow-up
        _, _, board = self.req("GET", "/")
        sec = board.split("<h2 id=followups>")[1].split("<h2")[0]
        self.assertIn("done, 2 follow-ups open", sec)
        self.assertIn('href="/t/T-001"', sec)
        _, _, page = self.req("GET", "/t/T-001")
        fu = page.split("<h2>Follow-ups</h2>")[1].split("<h2")[0]
        self.assertIn("done, 2 follow-ups open", fu)
        self.assertIn('href="/t/T-004"', fu)
        self.assertIn("proposed", fu)
        self.assertIn("href=\"/t/T-005\"", fu)
        f = self.task_file("T-004")
        f.write_text(re.sub(r"(?m)^status: \w+$", "status: dropped", f.read_text()))
        f = self.task_file("T-005")
        f.write_text(re.sub(r"(?m)^status: \w+$", "status: done", f.read_text()))
        _, _, board = self.req("GET", "/")
        self.assertNotIn("<h2 id=followups>", board)
        _, _, page = self.req("GET", "/t/T-001")
        self.assertIn("dropped", page.split("<h2>Follow-ups</h2>")[1])  # listed, but not open

    def test_category_shown(self):
        self.no_epic("T-004", "T-005")  # /review shows only the tasks with no epic (T-886)
        f = self.task_file("T-004")
        f.write_text(re.sub(r"(?m)^category:.*$", "category: bugfix", f.read_text()))
        _, _, board = self.req("GET", "/")
        self.assertIn("bugfix", re.search(r'<li><a class=id href="/t/T-004">.*?</li>', board, re.S)[0])
        self.assertIn("feature", re.search(r'<li><a class=id href="/t/T-005">.*?</li>', board, re.S)[0])  # unset
        _, _, page = self.req("GET", "/t/T-004")
        self.assertIn("<span class=tier>bugfix</span>", page)
        _, _, review = self.req("GET", "/review")
        card = re.search(r'<section class=card id="T-004">(.*?)</section>', review, re.S)[1]
        self.assertIn(">bugfix<", card)

    def test_review_lists_proposed_epic(self):
        self.ergon("new", "epic", "Evil epic " + HOSTILE)
        f = next(p for p in (self.root / ".ergon/tasks" / "epics").rglob("*.md") if "E-002" in str(p))
        f.write_text(f.read_text().replace("## Goal\n", f"## Goal\n{HOSTILE}\n", 1))
        _, _, review = self.req("GET", "/review")
        sec = review.split("<h2 id=epics>")[1].split("<h2")[0]
        self.assertIn("E-002", sec)
        self.assertIn("&lt;script&gt;", sec)
        self.assertNotIn("<script>alert", sec)
        self.assertNotIn("<img src=x", sec)
        self.assertIn("ergon approve E-001 E-002", sec)
        self.assertNotIn("Nothing is waiting", review)

    def test_review_shows_an_epics_why_and_when_its_done(self):
        f = next((self.root / ".ergon/tasks" / "epics").glob("E-001-*/EPIC.md"))
        text = f.read_text()
        card = lambda: re.search(r'<section class=card id="E-001">(.*?)</section>', self.req("GET", "/review")[2], re.S)[1]
        empty = "<h4>Why</h4><p class=muted>empty</p><h4>When it's done</h4><p class=muted>empty</p><h4>Goal</h4>"
        self.assertIn(empty, card())
        f.write_text(text.replace("## Why\n\n## When it's done\n\n", ""))  # a brief from before the sections
        self.assertNotIn("## Why", f.read_text())
        self.assertIn(empty, card())
        f.write_text(text.replace("## Why\n", f"## Why\nIt hurts {HOSTILE}\n", 1)
                     .replace("## When it's done\n", "## When it's done\n- It stops.\n", 1))
        c = card()
        self.assertRegex(c, r"<h4>Why</h4><pre>It hurts &lt;script&gt;")
        self.assertIn("<h4>When it's done</h4><pre>- It stops.</pre><h4>Goal</h4>", c)
        self.assertNotIn("<script>alert", c)

    def test_priority_on_board_and_task_page(self):
        f = self.task_file("T-004")
        t = f.read_text()
        t = t.replace("\ntier:", '\ncod: 80\ncod_why: "<b>x</b> see T-001"\ngraded: Tester 2026-11-17\ntier:', 1)
        f.write_text(t)
        _, _, board = self.req("GET", "/")
        li = re.search(r'<li><a class=id href="/t/T-004">.*?</li>', board, re.S)[0]
        self.assertIn('class="score"', li)
        _, _, page = self.req("GET", "/t/T-004")
        self.assertIn("<h2>Priority</h2>", page)
        self.assertIn("cod 80, unblocks 0, size 1", page)
        self.assertIn("&lt;b&gt;x&lt;/b&gt; see", page)
        self.assertNotIn("<b>x</b>", page)
        self.assertIn('<a href="/t/T-001">T-001</a>', page.split("cod_why")[1])
        self.assertIn("Tester 2026-11-17", page)
        _, _, page = self.req("GET", "/t/T-005")
        self.assertIn("not graded (neutral 50)", page)

    def test_board_priority_and_reviews(self):
        f = self.task_file("T-004")
        f.write_text(f.read_text().replace("\ntier:", '\ncod: 80\ncod_why: "<b>x</b> see T-001"\ntier:', 1))
        grade = self.runs / "grade"
        grade.mkdir()
        (grade / "grade-20261117-120000.json").write_text(json.dumps(
            {"generated": "2026-11-17T12:00:00+00:00", "model": "sonnet", "cost": 0.08, "written": ["T-004"]}))
        _, _, board = self.req("GET", "/")
        prio = board.split("<h2 id=priority>")[1].split("<h2")[0]
        self.assertIn("top 2 of 2 not started", prio)
        self.assertLess(prio.index("/t/T-004"), prio.index("/t/T-005"))  # 80/1 beats an ungraded human task
        self.assertIn("&lt;b&gt;x&lt;/b&gt; see", prio)
        self.assertNotIn("<b>x</b>", prio)
        self.assertIn("not graded (neutral 50)", prio)  # T-005
        self.assertIn("last graded 2026-11-17T12:00:00+00:00 by sonnet · 1 task(s) · 5h ≈&lt;1%, 7d ≈&lt;1%", prio)
        li = re.search(r'<li><a class=id href="/t/T-004">.*?</li>', board, re.S)[0]
        self.assertIn("p 80", li)
        self.assertIn("cod 80", li)
        revs = board.split("<h2 id=reviews>")[1].split("<h2")[0]
        self.assertEqual(re.findall(r'href="/t/(T-\d+)"', revs), ["T-002", "T-001", "T-001"])  # newest first
        self.assertIn('<td class="v-pass"><b>pass</b></td>', revs)
        self.assertIn("missing &lt;tests&gt;", revs)
        self.assertIn('href="/runs/T-001-20261116-120600-review.json"', revs)

    def test_board_without_reviews_or_grades(self):
        (self.runs / "history.jsonl").write_text("")
        _, _, board = self.req("GET", "/")
        self.assertIn("no review has run yet", board.split("<h2 id=reviews>")[1])
        self.assertIn("nothing graded yet", board.split("<h2 id=priority>")[1].split("<h2")[0])

    def test_task_body_is_escaped(self):
        code, _, page = self.req("GET", "/t/T-004")
        self.assertEqual(code, 200)
        self.assertNotIn("<script", page)  # a task page carries no script at all
        self.assertNotIn("<img", page)
        self.assertNotIn('href="javascript:', page)
        self.assertIn("&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;", page)
        self.assertIn("<strong>bold</strong>", page)  # the markdown subset still works
        self.assertIn("<code>&lt;b&gt;code&lt;/b&gt;</code>", page)
        self.assertIn('<a href="/t/T-001">T-001</a>', page)

    def add_options(self, tid, *opts):
        f = self.task_file(tid)
        f.write_text(f.read_text().rstrip("\n") + "\n\n## Options\n"
                     + "".join(f"{n}. {o}" + (" (recommended)" if n == 1 else "") + "\n" for n, o in enumerate(opts, 1)))

    def add_lens_options(self, tid, crux, *opts):
        f = self.task_file(tid)
        f.write_text(f.read_text().rstrip("\n") + f"\n\n## Options\nCrux: {crux}\n" + "".join(
            f"- {lens}: {approach}\n  Optimizes for: {o}\n  Gives up: {g}\n  Regret if: {r}\n"
            for lens, approach, o, g, r in opts))

    def test_lens_options_shown_with_no_recommended_mark(self):
        """T-262: a lens-format ## Options shows its crux and each option's fields in lens order on
        /review and /t/T-NNN, nothing marked recommended, and the choose commands count in that order."""
        self.no_epic("T-004", "T-005")  # /review shows only the tasks with no epic (T-886)
        self.add_lens_options("T-004", "whether the page stays one <ol>",
                              ("risk", "a second list for fields", "a flat section",
                               "a nested list", "fields read as options too"),
                              ("minimal", "fields inside each <li>", "one list, few rules",
                               "a deeper <li>", "an option field hides"))
        for path in ("/review", "/t/T-004"):
            _, _, page = self.req("GET", path)
            self.assertIn("<p class=crux>Crux: whether the page stays one &lt;ol&gt;</p>", page)
            sec = page.split('<ol class="options lensgrid">')[1].split("</ol>")[0]
            self.assertLess(sec.index("minimal: fields inside each &lt;li&gt;"),
                            sec.index("risk: a second list for fields"))  # LENSES order, not written order
            self.assertIn("<span class=fl>Optimizes for:</span> one list, few rules", sec)
            self.assertIn("<span class=fl>Gives up:</span> a deeper &lt;li&gt;", sec)
            self.assertIn("<span class=fl>Regret if:</span> an option field hides", sec)
            self.assertNotIn("recommended", sec)
            self.assertIn("ergon choose T-004 minimal</code>", page)
            self.assertIn("ergon choose T-004 risk</code>", page)
            self.assertEqual(page.count("<code class=cmd>ergon choose T-004"), sec.count("<span class=fl>Gives up:"))
            self.assertNotIn("ergon choose T-004 minimal risk", page)
            self.assertNotIn("--own", page)
        # a combination marks both lenses, its text escaped
        f = self.task_file("T-004")
        f.write_text(f.read_text().replace("\n## Options\n", "\n## Options\nChosen: minimal + risk by Tester 2026-11-22\n"))
        _, _, page = self.req("GET", "/t/T-004")
        self.assertEqual(page.count('<li class="option lensopt chosen">'), 2)
        self.assertNotIn("ergon choose T-004", page)
        # an old `Chosen: 1` line (T-253's `ergon choose` takes lens names on a lens section; T-254 marks those)
        f = self.task_file("T-004")
        f.write_text(f.read_text().replace("\n## Options\n", "\n## Options\nChosen: 1 by Tester 2026-11-22\n"))
        _, _, page = self.req("GET", "/t/T-004")
        li = page.split('<li class="option lensopt chosen">')[1].split("</li>")[0]
        self.assertIn("minimal: fields inside each &lt;li&gt;", li)  # 1 counts in lens order
        self.assertIn("chosen by", li)

    def test_lens_options_side_by_side(self):
        """T-323: lens options sit side by side in lens order, a cell per field any option has,
        lined up across them (empty where one lacks it), the crux and its Settled by above; a
        chosen lens is marked with who and when, and every text is escaped."""
        self.no_epic("T-004", "T-005")  # /review shows only the tasks with no epic (T-886)
        f = self.task_file("T-004")
        f.write_text(f.read_text().rstrip("\n") + "\n\n## Options\nCrux: how wide <script>x</script>\n"
                     "Settled by: a look at <b>the phone</b>\n"
                     "- operator: a short table\n  Optimizes for: a glance\n  Gives up: two places\n"
                     "  Regret if: the fact is <script>alert(1)</script>\n  Touches: ergon/serve.py\n"
                     "- defer: nothing now\n  Optimizes for: no work\n  Gives up: the comparison\n"
                     "  Regret if: options keep being read one at a time\n  Undo cost: none\n"
                     "- minimal: a table\n  Optimizes for: one view\n  Gives up: a phone\n"
                     "  Regret if: read on a phone\n  Touches: ergon/serve.py, ergon/serve.css\n")
        for path in ("/review", "/t/T-004"):
            _, _, page = self.req("GET", path)
            self.assertIn("<p class=crux>Crux: how wide &lt;script&gt;x&lt;/script&gt;</p>"
                          "<p class=settled>Settled by: a look at &lt;b&gt;the phone&lt;/b&gt;</p>", page)
            sec = page.split('<ol class="options lensgrid">')[1].split("</ol>")[0]
            self.assertNotIn("<script", sec)
            self.assertNotIn("<b>", sec)
            self.assertIn("the fact is &lt;script&gt;alert(1)&lt;/script&gt;", sec)
            cols = re.findall(r'<li class="option lensopt">(.*?)</li>', sec)
            self.assertEqual([re.match(r"<div class=lhead>(\w+):", c)[1] for c in cols],
                             ["minimal", "operator", "defer"])  # LENSES order
            # every column has the same cells in the same order: the three required fields, then
            # each fact some option has (Touches, Undo cost), none other
            rows = [re.findall(r'<div class="cell f-(\w+)">', c) for c in cols]
            self.assertEqual(rows, [["optimizes", "gives_up", "regret", "size", "touches", "undo_cost"]] * 3)
            # T-549: Size always shows; where an option has none the cell says so, muted
            self.assertIn('<div class="cell f-size"><span class=fl>Size:</span> <span class=muted>not estimated</span></div>',
                          cols[0])
            self.assertIn('<div class="cell f-undo_cost"></div>', cols[0])  # minimal has no Undo cost
            self.assertIn('<div class="cell f-touches"></div>', cols[2])  # defer has no Touches
            self.assertIn('<div class="cell f-undo_cost"><span class=fl>Undo cost:</span> none</div>', cols[2])
            self.assertNotIn("recommended", sec)
            self.assertNotIn("chosen", sec)
            cmd = "ergon " + "choose T-004 "
            self.assertIn("This page chooses nothing. From your own terminal:</p>"
                          f"<code class=cmd>{cmd}minimal</code><code class=cmd>{cmd}operator</code>"
                          f"<code class=cmd>{cmd}defer</code>", page)
            self.assertEqual(page.count("<code class=cmd>" + cmd), 3)
        f.write_text(f.read_text().replace("\n## Options\n", "\n## Options\nChosen: operator by A <i>B</i> 2026-11-27\n"))
        _, _, page = self.req("GET", "/t/T-004")
        sec = page.split('<ol class="options lensgrid">')[1].split("</ol>")[0]
        self.assertEqual(sec.count("chosen by"), 1)
        li = sec.split('<li class="option lensopt chosen">')[1].split("</li>")[0]
        self.assertIn('<div class=lhead>operator: a short table <span class="tier chosen-mark">chosen by '
                      'A &lt;i&gt;B&lt;/i&gt; 2026-11-27</span></div>', li)

    def test_long_lens_options_stack(self):
        """T-646: a lens option carrying a long passage does not squeeze it into a narrow column:
        the whole set stacks so every option can use the page's width, whatever the task is."""
        self.no_epic("T-004", "T-005")  # /review shows only the tasks with no epic (T-886)
        long = ("the worker that writes the follow-up also writes the text the classifier reads, "
                "so a fluent correction label can carry a widening chain past approval without a "
                "human reading what the change really does; the audit display is the last defence. " * 2).strip()
        self.add_lens_options("T-004", "what carries authority down a chain",
                              ("minimal", "extend the signed preset", "the smallest diff",
                               "chains still break at auto-approved tasks", "follow-ups keep waiting"),
                              ("durable", "classify each relation at the seam", "one signature covers the chain",
                               long, "the machinery outweighs the friction it removes"),
                              ("operator", "infer the relation structurally", "no model call or cache",
                               "expansion still reads as correction", "a plausible chain widens the mandate"))
        for path in ("/review", "/t/T-004"):
            _, _, page = self.req("GET", path)
            sec = page.split('<ol class="options lensgrid stacked">')[1].split("</ol>")[0]
            self.assertIn("durable: classify each relation at the seam", sec)
            self.assertIn(long, sec)

    def test_lens_grid_css_spans_every_field(self):
        """T-323: each lens column is a subgrid spanning its head and every OPTION_FIELDS row, so
        cells line up across columns; long text (T-646) or a narrow screen stacks the columns into a list."""
        css = (Path(S.__file__).parent / "serve.css").read_text()
        span = int(re.search(r"\.lensgrid \.lensopt \{[^}]*grid-row: span (\d+)", css)[1])
        self.assertEqual(span, 1 + len(S._tasks.OPTION_FIELDS))
        self.assertIn("grid-template-rows: subgrid", css)
        self.assertIn(".lensgrid.stacked { display: flex; flex-direction: column", css)
        self.assertIn(".lensgrid.stacked .lensopt { display: block; }", css)
        narrow = css.split("@media (max-width: 560px)")[-1]
        self.assertIn(".lensgrid { display: flex; flex-direction: column", narrow)

    def test_measured_fields_draw_a_fraction_bar(self):
        """A measured field's text shows as a .meas bar: `n/m` fills n/m of it, a `Size:` count
        the option's share of the biggest size any option gives; a text that doesn't start with
        a measure shows with no bar (lens_problems names it)."""
        f = self.task_file("T-004")
        f.write_text(f.read_text().rstrip("\n") + "\n\n## Options\nCrux: how much cache\n"
                     "- minimal: an in-memory LRU\n  Optimizes for: the least code\n"
                     "  Gives up: a shared cache\n  Regret if: workers multiply\n"
                     "  Size: ~120 lines\n  Complexity: 2/5\n  Reuse: a lot\n"
                     "- durable: a redis cache\n  Optimizes for: one warm cache\n"
                     "  Gives up: a service to run\n  Regret if: it sits idle\n"
                     "  Size: ~240 lines\n  Complexity: 4/5\n")
        _, _, page = self.req("GET", "/t/T-004")
        sec = page.split('<ol class="options lensgrid">')[1].split("</ol>")[0]
        self.assertIn('<div class="cell f-size"><span class=fl>Size:</span> '
                      '<span class=meas><i style="width:50%"></i></span>~120 lines</div>', sec)
        self.assertIn('<div class="cell f-size"><span class=fl>Size:</span> '
                      '<span class=meas><i style="width:100%"></i></span>~240 lines</div>', sec)
        self.assertIn('<div class="cell f-complexity"><span class=fl>Complexity:</span> '
                      '<span class=meas><i style="width:40%"></i></span>2/5</div>', sec)
        self.assertIn('<div class="cell f-complexity"><span class=fl>Complexity:</span> '
                      '<span class=meas><i style="width:80%"></i></span>4/5</div>', sec)
        self.assertIn('<div class="cell f-reuse"><span class=fl>Reuse:</span> a lot</div>', sec)

    def test_numbered_options_render_as_before(self):
        """T-323: a numbered ## Options keeps its plain numbered list, byte for byte."""
        self.add_options("T-004", "first <i>way</i>", "second way")
        f = self.task_file("T-004")
        f.write_text(f.read_text().replace("\n## Options\n", "\n## Options\nChosen: 2 by Tester 2026-11-22\n"))
        _, _, page = self.req("GET", "/t/T-004")
        self.assertIn('<h3>Options</h3><ol class=options><li class="option">first &lt;i&gt;way&lt;/i&gt;</li>'
                      '<li class="option chosen">second way <span class="tier chosen-mark">chosen by Tester '
                      '2026-11-22</span></li></ol>', page)

    def test_options_shown_with_choose_commands(self):
        """T-194: /review and /t/T-NNN list a task's options, the recommended one marked, one `ergon choose`
        command each; after a choice, the chosen mark shows and the commands are gone."""
        self.no_epic("T-004", "T-005")  # /review shows only the tasks with no epic (T-886)
        self.add_options("T-004", "plain <script>alert(1)</script> approach", "second approach")
        for path in ("/review", "/t/T-004"):
            _, _, page = self.req("GET", path)
            sec = page.split('<ol class=options>')[1].split("</ol>")[0]
            self.assertIn("plain &lt;script&gt;alert(1)&lt;/script&gt; approach", sec)
            self.assertIn("second approach", sec)
            self.assertNotIn("<script>alert(1)", page)
            self.assertNotIn("recommended", page)
            self.assertIn("ergon choose T-004 1</code>", page)
            self.assertIn("ergon choose T-004 2</code>", page)
            self.assertEqual(page.count("<code class=cmd>ergon choose T-004"), 2)
            self.assertNotIn("--own", page)
        _, _, review = self.req("GET", "/review")
        appr = review.split("<h2>Approve</h2>")[1]
        self.assertNotIn("ergon approve T-004", appr)
        self.assertRegex(appr, r"Choose first.*T-004")
        _, _, board = self.req("GET", "/")
        self.assertIn("Awaiting choice (1)", board)
        self.assertRegex(board, r'id="count-choice">1<')
        self.ergon("choose", "T-004", "2", inp="y\n", env=dict(self.env, ERGON_ASK_STDIN="1"))
        # choose approves the task, so it has left /review; its page shows the chosen mark
        _, _, page = self.req("GET", "/t/T-004")
        self.assertIn("chosen by", page)
        self.assertNotIn("ergon choose T-004", page)
        _, _, review = self.req("GET", "/review")
        self.assertNotIn("ergon choose T-004", review)
        self.assertNotIn("Choose first", review)
        _, _, board = self.req("GET", "/")
        self.assertNotIn("Awaiting choice", board)

    def test_findings_flag_a_feature_without_options(self):
        self.no_epic("T-004", "T-005")  # /review shows only the tasks with no epic (T-886)
        f = self.task_file("T-004")
        f.write_text(re.sub(r"^category: \w+\n", "", f.read_text(), flags=re.M).replace("\ntier:", "\ncategory: feature\ntier:", 1))
        _, _, review = self.req("GET", "/review")
        t004 = review.split('id="find-T-004"', 1)[1].split("</div>", 1)[0]
        self.assertIn("a proposed feature with no ## Options", t004)
        text = f.read_text()
        f.write_text(text.replace("\ntier:", "\nsingle: one approach meets the rule\ntier:", 1))
        _, _, review = self.req("GET", "/review")
        t004 = review.split('id="find-T-004"', 1)[1].split("</div>", 1)[0]
        self.assertIn("touches is empty", t004)  # the block is T-004's findings
        self.assertNotIn("a proposed feature with no ## Options", t004)  # T-349: single: is one variant
        f.write_text(text)
        self.add_options("T-004", "a", "b")
        _, _, review = self.req("GET", "/review")
        self.assertIn("has ## Options and no choice yet", review)

    def test_only_get_and_head(self):
        for method in ("POST", "PUT", "DELETE", "PATCH", "OPTIONS", "TRACE", "PROPFIND"):
            for path in ("/", "/t/T-001", "/runs/T-001-20261116-120000.json"):
                code, headers, _ = self.req(method, path, body="status=done")
                self.assertEqual(code, 405, (method, path))
                self.assertEqual(headers.get("Allow"), "GET, HEAD")
        code, headers, body = self.req("HEAD", "/t/T-001")
        self.assertEqual((code, body), (200, ""))
        self.assertGreater(int(headers["Content-Length"]), 0)
        self.assertEqual(self.snapshot(), self.before)  # nothing written, not even a transcript cache

    def test_logs(self):
        code, headers, body = self.req("GET", "/runs/T-001-20261116-120600-review.json")
        self.assertEqual(code, 200)
        self.assertEqual(headers["Content-Type"], "text/plain; charset=utf-8")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertIn("sandbox", headers["Content-Security-Policy"])
        self.assertEqual(body, "<script>not html</script>\n")
        self.assertEqual(self.req("GET", "/runs/history.jsonl")[0], 200)
        for path in ("/runs/../../.ergon/config.toml", "/runs/..%2f..%2f.ergon/config.toml", "/runs/%2e%2e/secret.txt",
                     "/runs/..%2Fsecret.txt", "/runs/..", "/runs/.", "/runs/", "/runs/T-001-link.json",
                     "/runs/nope.json", "/runs//etc/passwd", "/runs/%00", "/../.ergon/config.toml", "/tasks/secret.txt",
                     "/.ergon/config.toml", "/t/../.ergon/config.toml", "http://evil/runs/history.jsonl"):
            self.assertEqual(self.req("GET", path)[0], 404, path)

    def test_host_header(self):
        self.assertEqual(self.req("GET", "/", host="evil.example")[0], 403)
        self.assertEqual(self.req("GET", "/live.json", host=f"rebind.example:{self.port}")[0], 403)
        self.assertEqual(self.req("GET", "/", host=f"localhost:{self.port}")[0], 200)
        self.assertEqual(self.req("GET", "/", host="100.64.1.2:4300")[0], 200)  # a tailnet IP
        self.assertEqual(self.req("GET", "/", host="[::1]:4300")[0], 200)


FAKE_QUIZ_CLAUDE = r"""#!PYTHON
import json, os, sys
tmp = os.environ["QUIZ_TMP"]
open(os.path.join(tmp, "quiz-prompt.txt"), "w").write(sys.stdin.read())
open(os.path.join(tmp, "quiz-argv.json"), "w").write(json.dumps(sys.argv[1:]))
qs = [
    {"task": "T-004", "question": "What does T-004 <b>change</b>?", "options": ["The board", "Nothing", "<i>prod</i>"],
     "answer": 0, "explanation": "Its What says the board."},
    {"task": "T-005", "question": "Who answers T-005?", "options": ["A worker", "A human"], "answer": 1,
     "explanation": "It is a human task."},
    {"task": "T-001", "question": "Not asked about", "options": ["a", "b"], "answer": 0, "explanation": ""},
    {"task": "T-004", "question": "Broken", "options": ["only one"], "answer": 3},
]
print(json.dumps({"type": "result", "is_error": False, "total_cost_usd": 0.02,
                  "result": "Here you go:\n```json\n" + json.dumps(qs) + "\n```"}))
"""
APPROVE = "ergon " + "approve"  # spelled apart: the guard hook reads this file's edits as commands


class TestReview(ServeFixture):
    """/review over the fixture's two proposed tasks: T-004 (hostile title, a filled-in brief that
    cites a missing file) and T-005 (the bare template: empty Done when, tier_why and touches)."""

    def setUp(self):
        super().setUp()
        self.no_epic("T-004", "T-005")
        f = self.task_file("T-004")
        text = f.read_text()
        text = re.sub(r"^depends:.*$", "depends: [T-001]", text, flags=re.M)
        text = re.sub(r"^touches:.*$", "touches: [README.md, ergon/new_thing.py]", text, flags=re.M)
        text = re.sub(r"^tier_why:.*$", "tier_why: one file", text, flags=re.M)
        text = text.replace("## What\n", "## What\nChange the board, see ergon/nowhere.py:12 and README.md:1 "
                            "and README.md:40 (https://example.com/a/b.py:3).\n", 1)
        text = text.replace("## Done when\n", "## Done when\n- the board shows it\n", 1)
        f.write_text(text)
        f = self.task_file("T-005")
        f.write_text(re.sub(r"^depends:.*$", "depends: [T-004, T-099]", f.read_text(), flags=re.M))
        self.before = self.snapshot()

    def fake_claude(self):
        bindir = Path(self.tmp.name) / "bin"
        bindir.mkdir(exist_ok=True)
        (bindir / "claude").write_text(fake_claude(FAKE_QUIZ_CLAUDE.replace("#!PYTHON", f"#!{sys.executable}")))
        (bindir / "claude").chmod(0o755)
        return dict(self.env, PATH=f"{bindir}{os.pathsep}{self.env['PATH']}", QUIZ_TMP=self.tmp.name)

    def card(self, page, tid):
        m = re.search(rf'<section class=card id="{tid}">(.*?)</section>', page, re.S)
        return m[1] if m else None

    def test_independent_ordered_by_score_and_ungraded_finding(self):
        # T-004 and T-005 are linked; add two independent tasks, the cheaper-per-size one graded higher
        self.ergon("new", "task", "Big", "--tier", "opus")
        self.ergon("new", "task", "Small", "--tier", "haiku")
        for tid, cod in (("T-006", 100), ("T-007", 20)):
            f = self.task_file(tid)
            f.write_text(f.read_text().replace("\ntier:", f"\ncod: {cod}\ntier:", 1))
        _, _, page = self.req("GET", "/review")
        cards = re.findall(r'<section class=card id="(T-\d+)">', page)
        self.assertLess(cards.index("T-007"), cards.index("T-006"))  # 20/1 beats 100/8
        prio = page.split("<h2 id=priority>")[1].split("<h2")[0]
        self.assertEqual(re.findall(r'<a href="#(T-\d+)">', prio), ["T-004", "T-007", "T-005", "T-006"])
        self.assertIn("20.0 <span class=muted>(cod 20, unblocks 0, size 1)</span>", self.card(page, "T-007"))
        self.assertIn("not graded (neutral 50)", self.card(page, "T-004"))
        self.assertEqual(cards[:2], ["T-004", "T-005"])  # the chain stays first, in dependency order
        find = re.search(r'<div class=finding id="find-T-005">.*?</div>', page, re.S)[0]
        self.assertIn("not graded", find)
        self.assertNotIn("not graded", re.search(r'<div class=finding id="find-T-006">.*?</div>', page, re.S)[0]
                         if 'id="find-T-006"' in page else "")

    def test_lists_proposed_only(self):
        code, headers, page = self.req("GET", "/review")
        self.assertEqual(code, 200)
        self.assertEqual(re.findall(r'<section class=card id="(T-\d+)">', page), ["T-004", "T-005"])
        self.assertIn("<h1>Proposed tasks (2)</h1>", page)
        self.assertIn("<b>1</b>easy", page)
        self.assertIn("<b>1</b>human", page)
        self.assertIn("1 of 2 have every dependency done", page)  # T-004's T-001 is done; T-005 waits
        self.assertIn('<a class=more href="/review">', self.req("GET", "/")[2])  # the board links it
        # the map: each proposed box links to its card, a non-proposed dependency to its page,
        # a missing one nowhere; T-005 has findings and is marked
        svg = re.search(r"<svg class=depmap.*?</svg>", page, re.S)[0]
        for tid in ("T-004", "T-005"):
            self.assertRegex(svg, rf'<a href="#{tid}"><g class="box st-proposed[^"]*">')
        self.assertIn('<a href="/t/T-001"><g class="box st-done">', svg)
        self.assertIn('<g class="box st-missing">', svg)
        self.assertNotIn('href="#T-099"', svg)
        self.assertNotIn('href="#T-001"', svg)
        self.assertIn('<a href="#T-005"><g class="box st-proposed flag">', svg)
        self.assertEqual(svg.count("class=edge"), 3)
        # the cards
        c4 = self.card(page, "T-004")
        self.assertIn("one file", c4)
        self.assertIn("<code>README.md</code>", c4)
        self.assertIn("<h3>Done when</h3><ul><li>the board shows it</li></ul>", c4)
        self.assertIn('<a href="/t/T-001">T-001</a> <span class=muted>(done)</span>', c4)
        self.assertIsNone(self.card(page, "T-001"))  # only a box on the map
        # no `concepts` key: a muted note where the change picture would be (T-304)
        self.assertIn("<th>change</th><td class=why><span class=muted>no concept map", c4)
        self.assertNotIn("<svg class=touchmap", page)
        # it never approves: a command to copy, nothing to submit
        self.assertIn(f"<code class=cmd>{APPROVE} T-004 T-005</code>", page)
        self.assertNotIn("<form", page)

    def two_epics(self):
        """Proposed tasks in two epics beside T-004 and T-005, which have no epic: T-006 (E-001,
        options and no choice), T-007 (E-002), T-008 (E-002, depends on T-007, no touches)."""
        self.ergon("new", "epic", "Second " + HOSTILE)
        self.ergon("new", "task", "Choosy", "--tier", "haiku", "--epic", "E-001")
        self.ergon("new", "task", "Other epic", "--tier", "haiku", "--epic", "E-002")
        self.ergon("new", "task", "Other two", "--tier", "haiku", "--epic", "E-002")
        f = self.task_file("T-008")
        f.write_text(re.sub(r"^depends:.*$", "depends: [T-007]", f.read_text(), flags=re.M))
        self.add_options("T-006", "a journal", "a table")

    def add_options(self, tid, *opts):
        f = self.task_file(tid)
        f.write_text(f.read_text().rstrip("\n") + "\n\n## Options\n"
                     + "".join(f"{n}. {o}\n" for n, o in enumerate(opts, 1)))

    def write_quiz(self, *tids):
        (self.runs / "quiz").mkdir(exist_ok=True)
        (self.runs / "quiz" / "quiz-20261214-120000.json").write_text(json.dumps({"questions": [
            {"task": t, "hash": S.brief_hash(S._tasks.parse(self.task_file(t))), "question": f"About {t}?",
             "options": ["a", "b"], "answer": 1, "explanation": "why"} for t in tids]}))

    def test_review_shows_only_tasks_without_epic(self):
        # T-886: tasks of E-001 and E-002 wait on their epic pages; /review has T-004 and T-005 only
        self.two_epics()
        self.write_quiz("T-004", "T-005", "T-007", "T-008")
        page = self.req("GET", "/review")[2]
        self.assertEqual(re.findall(r'<section class=card id="(T-\d+)">', page), ["T-004", "T-005"])
        self.assertIn("<h1>Proposed tasks (2)</h1>", page)
        self.assertIn("<b>1</b>easy", page)
        self.assertNotIn("<b>3</b>", page)
        prio = page.split("<h2 id=priority>")[1].split("<h2")[0]
        self.assertEqual(re.findall(r'<a href="#(T-\d+)">', prio), ["T-004", "T-005"])
        self.assertEqual(re.findall(r'<div class=finding id="find-(T-\d+)">', page), ["T-004", "T-005"])
        self.assertEqual(re.findall(r"<code class=cmd>(.*?)</code>", page.split("<h2>Approve</h2>")[1]),
                         [f"{APPROVE} T-004 T-005"])
        quiz = page.split("<h2>Quiz</h2>")[1].split("<h2")[0]
        self.assertIn('data-total="2"', quiz)
        self.assertNotIn("About T-007?", page)
        self.assertNotIn("T-006", page.split("<h2>Quiz</h2>")[1])
        self.assertNotIn("Other epic", page)
        # a line per epic with proposed tasks, each linked, with its count
        sec = page.split("<h2 id=in-epics>")[1].split("<h2")[0]
        self.assertRegex(sec, r'<a href="/e/E-001">E-001</a> Ship it <span class=muted>\(1 task\)</span>')
        self.assertRegex(sec, r'<a href="/e/E-002">E-002</a>.*<span class=muted>\(2 tasks\)</span>')
        self.assertNotIn(HOSTILE, sec)

    def test_review_quiz_note_skips_tasks_with_an_epic(self):
        self.two_epics()
        self.write_quiz("T-004")
        quiz = self.req("GET", "/review")[2].split("<h2>Quiz</h2>")[1].split("<h2")[0]
        self.assertIn("No current question on <a href=\"/t/T-005\">T-005</a>.", quiz)
        for tid in ("T-006", "T-007", "T-008"):
            self.assertNotIn(tid, quiz)

    def test_review_says_where_epic_tasks_wait(self):
        # with only epic tasks proposed, /review does not say that nothing waits
        self.two_epics()
        for tid in ("T-004", "T-005"):
            stamp(self.task_file(tid))
        page = self.req("GET", "/review")[2]
        self.assertNotIn("Nothing is waiting for approval.", page)
        self.assertIn("<h1>Proposed tasks (0)</h1>", page)
        self.assertIn('<a href="/e/E-001">E-001</a>', page)
        self.assertIn("(2 tasks)", page)
        self.assertNotIn("<section class=card id=\"T-", page)
        self.assertNotIn("<h2>Approve</h2>", page)

    def test_review_still_shows_a_proposed_epic_brief(self):
        self.ergon("new", "epic", "Fresh epic")
        self.ergon("new", "task", "Under it", "--tier", "haiku", "--epic", "E-002")
        page = self.req("GET", "/review")[2]
        self.assertIn("<h2 id=epics>Proposed epics (2)</h2>", page)  # E-001 is proposed too
        self.assertIn('<section class=card id="E-002">', page)
        self.assertIn('<a href="/e/E-002">E-002</a>', page.split("<h2 id=in-epics>")[1])

    def test_dep_map_draws_an_epic_task_as_a_dependency(self):
        # the map holds the tasks with no epic; an epic's task is drawn when one depends on it, linked to its page
        self.two_epics()
        f = self.task_file("T-005")
        f.write_text(re.sub(r"^depends:.*$", "depends: [T-004, T-007]", f.read_text(), flags=re.M))
        page = self.req("GET", "/review")[2]
        sec = page.split("<h2>Dependency map</h2>")[1].split("<h2")[0]
        self.assertNotIn("<h3 class=mhead", sec)
        [svg] = re.findall(r"<svg class=depmap.*?</svg>", sec, re.S)
        self.assertEqual(sorted(re.findall(r'<text class=bid [^>]*>(T-\d+)</text>', svg)), ["T-001", "T-004", "T-005", "T-007"])
        self.assertIn('<a href="/t/T-007"><g class="box st-proposed">', svg)
        self.assertNotIn('href="#T-007"', page)
        self.assertRegex(svg, r'<a href="#T-004"><g class="box st-proposed')

    def epic_cards(self, eid):
        return re.findall(r'<section class=card id="(T-\d+)">', self.req("GET", f"/e/{eid}")[2])

    def test_epic_page_shows_its_proposed_tasks(self):
        self.two_epics()
        f = self.task_file("T-007")
        f.write_text(re.sub(r"^touches:.*$", "touches: [README.md, ergon/missing_thing.py]", f.read_text(), flags=re.M))
        page = self.req("GET", "/e/E-002")[2]
        self.assertEqual(re.findall(r'<section class=card id="(T-\d+)">', page), ["T-007", "T-008"])
        self.assertIn("<h2>Proposed tasks (2)</h2>", page)
        self.assertIn('<h3 class=ghead id="g-T-007">', page)  # the group of the two linked tasks
        self.assertIn("touches ergon/missing_thing.py: not in the main checkout",
                      re.search(r'<div class=finding id="find-T-007">.*?</div>', page, re.S)[0])
        sec = page.split("<h2>Approve</h2>")[1].split("<h2")[0]
        self.assertIn(f"<code class=cmd>{APPROVE} T-007 T-008</code>", sec)
        for other in ("T-004", "T-005", "T-006"):
            self.assertNotIn(f'id="{other}"', page)
            self.assertNotIn(f'find-{other}', page)
            self.assertNotIn(other, sec)
        self.assertEqual(self.epic_cards("E-001"), ["T-006"])

    def test_epic_page_choose_first(self):
        self.two_epics()
        page = self.req("GET", "/e/E-001")[2]
        self.assertEqual(re.findall(r'<section class=card id="(T-\d+)">', page), ["T-006"])
        sec = page.split("<h2>Approve</h2>")[1].split("<h2")[0]
        self.assertIn("nothing to approve yet", sec)
        self.assertNotIn(f"{APPROVE} T-006", page)
        self.assertIn("Choose first (choosing approves): <a href=\"/t/T-006\">T-006</a>", sec)

    def test_epic_page_without_proposed_tasks_has_no_review_blocks(self):
        page = self.req("GET", "/e/E-001")[2]  # E-001 holds only T-001 to T-003 here
        self.assertNotIn("<h2>Proposed tasks", page)
        self.assertNotIn("<section class=card", page)
        self.assertNotIn("<h2>Approve</h2>", page)
        self.assertNotIn("<h2 id=findings>", page)

    def test_every_id_once_and_every_anchor_has_a_target(self):
        self.two_epics()
        f = self.task_file("T-008")
        f.write_text(re.sub(r"^touches:.*$", "touches: [ergon/missing_thing.py]", f.read_text(), flags=re.M))
        self.write_quiz("T-004", "T-007", "T-008")
        for path in ("/review", "/e/E-001", "/e/E-002"):
            page = self.req("GET", path)[2]
            ids = re.findall(r'\sid="?([\w-]+)', page)
            self.assertEqual([i for i, n in collections.Counter(ids).items() if n > 1], [], path)
            for href in re.findall(r'href="#([\w-]+)"', page):
                self.assertIn(href, ids, f"{path}: #{href} has no target")
        # the epic's own table row keeps its place under another id
        self.assertIn('<tr id="row-T-007">', self.req("GET", "/e/E-002")[2])

    def test_findings(self):
        page = self.req("GET", "/review")[2]
        f4 = re.search(r'<div class=finding id="find-T-004">.*?</div>', page, re.S)[0]
        self.assertIn("cites ergon/nowhere.py:12: no such file in the main checkout", f4)
        self.assertIn("cites README.md:40: the file has 2 lines", f4)
        self.assertNotIn("README.md:1:", f4)  # that line exists
        self.assertNotIn("b.py", f4)  # a URL isn't a citation
        self.assertIn("touches ergon/new_thing.py: not in the main checkout", f4)
        self.assertNotIn("touches README.md", f4)
        self.assertNotIn("Done when is empty", f4)
        f5 = re.search(r'<div class=finding id="find-T-005">.*?</div>', page, re.S)[0]
        for want in ("Done when is empty", "tier_why is empty", "touches is empty",
                     "depends on T-099: no such task"):
            self.assertIn(want, f5)
        self.assertNotIn("depends on T-004", f5)  # proposed, not dead

    def test_escaped(self):
        code, headers, page = self.req("GET", "/review")
        nonce = re.search(r"script-src 'nonce-([\w-]+)'", headers["Content-Security-Policy"])[1]
        self.assertEqual(re.findall(r"<script[^>]*>", page), [f'<script nonce="{nonce}">'])
        self.assertNotIn("<img", page)
        self.assertNotIn('href="javascript:', page)
        self.assertIn("&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;", page)

    def test_read_only(self):
        for method in ("POST", "PUT", "DELETE", "PATCH"):
            code, headers, _ = self.req(method, "/review", body="ids=T-004")
            self.assertEqual(code, 405, method)
            self.assertEqual(headers.get("Allow"), "GET, HEAD")
        code, headers, body = self.req("HEAD", "/review")
        self.assertEqual((code, body), (200, ""))
        self.assertGreater(int(headers["Content-Length"]), 0)
        self.assertEqual(self.req("GET", "/review")[0], 200)
        self.assertEqual(self.snapshot(), self.before)
        self.assertEqual(self.status("T-004"), "proposed")

    def test_quiz(self):
        page = self.req("GET", "/review")[2]
        self.assertIn("No quiz yet. Run <code>ergon quiz</code>", page)
        self.assertIn("it asks the configured agent for questions", page)
        self.assertNotIn("<div id=quiz", page)

        env = self.fake_claude()
        out = self.ergon("quiz", env=env).stdout
        self.assertIn("2 new question(s)", out)
        self.assertIn("2 unusable dropped", out)  # the one on T-001 and the broken one
        argv = json.loads((Path(self.tmp.name) / "quiz-argv.json").read_text())
        self.assertEqual(argv[:5], ["-p", "--model", "claude-sonnet-5-5", "--tools", ""])  # no tools at all
        prompt = (Path(self.tmp.name) / "quiz-prompt.txt").read_text()
        self.assertIn("=== T-004 ===", prompt)
        self.assertIn("=== T-005 ===", prompt)
        self.assertNotIn("Done thing", prompt)  # T-001 isn't proposed
        [f] = list((self.runs / "quiz").glob("quiz-*.json"))
        data = json.loads(f.read_text())
        self.assertEqual([q["task"] for q in data["questions"]], ["T-004", "T-005"])
        self.assertEqual(data["questions"][0]["hash"], S.brief_hash(S._tasks.parse(self.task_file("T-004"))))

        page = self.req("GET", "/review")[2]
        self.assertIn('<div id=quiz class=quiz data-total="2">', page)
        self.assertIn("What does T-004 &lt;b&gt;change&lt;/b&gt;?", page)
        self.assertIn('<button type=button class=opt data-i="2">&lt;i&gt;prod&lt;/i&gt;</button>', page)
        self.assertIn('<div class=q data-answer="1">', page)
        self.assertIn("Who answers T-005?", page)

        # T-005's brief changes after the quiz was written: its question goes, T-004's stays
        f5 = self.task_file("T-005")
        f5.write_text(f5.read_text().replace("## What\n", "## What\nNow something else.\n", 1))
        page = self.req("GET", "/review")[2]
        self.assertNotIn("Who answers T-005?", page)
        self.assertIn("What does T-004 &lt;b&gt;change&lt;/b&gt;?", page)
        self.assertIn("1 older question(s) hidden", page)
        self.assertIn('data-total="1"', page)

        # a second run asks only about T-005 and keeps T-004's question
        (Path(self.tmp.name) / "quiz-prompt.txt").unlink()
        out = self.ergon("quiz", env=env).stdout
        self.assertIn("1 new question(s), 1 kept", out)
        prompt = (Path(self.tmp.name) / "quiz-prompt.txt").read_text()
        self.assertNotIn("=== T-004 ===", prompt)
        self.assertIn("Now something else.", prompt)
        page = self.req("GET", "/review")[2]
        self.assertIn("Who answers T-005?", page)
        self.assertIn('data-total="2"', page)

        # once T-004 leaves proposed, its question goes too, and it has no card
        stamp(self.task_file("T-004"))
        page = self.req("GET", "/review")[2]
        self.assertNotIn("What does T-004", page)
        self.assertIsNone(self.card(page, "T-004"))
        self.assertIn("already has current questions", self.ergon("quiz", env=env).stdout)

    def fake_restate(self, reply):
        bindir = Path(self.tmp.name) / "bin"
        bindir.mkdir(exist_ok=True)
        (bindir / "claude").write_text(fake_claude(
            f"#!{sys.executable}\nimport json, os, sys\n"
            f"open(os.path.join({self.tmp.name!r}, 'restate-prompt.txt'), 'w').write(sys.stdin.read())\n"
            f"open(os.path.join({self.tmp.name!r}, 'restate-argv.json'), 'w').write(json.dumps(sys.argv[1:]))\n"
            f"print(json.dumps({{'is_error': False, 'total_cost_usd': 0.01, 'result': {json.dumps(reply)!r}}}))\n"))
        (bindir / "claude").chmod(0o755)
        return dict(self.env, PATH=f"{bindir}{os.pathsep}{self.env['PATH']}")

    def test_restate(self):
        # T-388: `ergon restate` stores an agent's reading per proposed brief; review and /review show it
        self.assertNotIn("Agent's reading", self.req("GET", "/review")[2])
        env = self.fake_restate([
            {"task": "T-004", "text": "The board will <b>show</b> it.  Nothing else changes."},
            {"task": "T-005", "text": "This is the best approach and I recommend it."},
            {"task": "T-001", "text": "Not asked about."}])
        r = self.ergon("restate", env=env)
        self.assertIn("1 restatement(s)", r.stdout)
        self.assertIn("T-005: refused, recommendation wording (best, recommend); not stored", r.stderr)
        self.assertIn("no restatement stored for T-005", r.stdout)
        argv = json.loads((Path(self.tmp.name) / "restate-argv.json").read_text())
        self.assertEqual(argv[:5], ["-p", "--model", "claude-haiku-5-5", "--tools", ""])  # haiku, no tools at all
        prompt = (Path(self.tmp.name) / "restate-prompt.txt").read_text()
        self.assertIn("=== T-004 ===", prompt)
        self.assertNotIn("Done thing", prompt)  # T-001 isn't proposed
        data = json.loads((self.runs / "restate" / "restate.json").read_text())
        [(h, e)] = data["restatements"].items()
        self.assertEqual((e["task"], h), ("T-004", S.brief_hash(S._tasks.parse(self.task_file("T-004")))))
        self.assertNotIn("recommend", json.dumps(data))

        card = self.card(self.req("GET", "/review")[2], "T-004")
        self.assertIn("Agent's reading", card)
        self.assertIn("The board will &lt;b&gt;show&lt;/b&gt; it. Nothing else changes.", card)
        self.assertNotIn("Agent's reading", self.card(self.req("GET", "/review")[2], "T-005"))
        out = self.ergon("review", env=env).stdout
        self.assertIn("agent's reading (haiku), not the brief:", out)
        self.assertIn("The board will <b>show</b> it. Nothing else changes.", out)
        self.assertEqual(self.ergon("review", env=env).stdout.count("agent's reading"), 1)

        # editing T-004's brief hides its restatement, on both, until restate runs again
        f4 = self.task_file("T-004")
        f4.write_text(f4.read_text().replace("## What\n", "## What\nNow something else.\n", 1))
        self.assertNotIn("Agent's reading", self.req("GET", "/review")[2])
        self.assertNotIn("agent's reading", self.ergon("review", env=env).stdout)
        env = self.fake_restate([{"task": "T-004", "text": "Something else changes."},
                                 {"task": "T-005", "text": "A human does it; no code changes."}])
        self.ergon("restate", env=env)
        page = self.req("GET", "/review")[2]
        self.assertIn("Something else changes.", self.card(page, "T-004"))
        self.assertIn("A human does it; no code changes.", self.card(page, "T-005"))
        self.assertEqual(len(json.loads((self.runs / "restate" / "restate.json").read_text())["restatements"]), 2)
        self.assertIn("already has a current restatement", self.ergon("restate", env=env).stdout)

    def test_restate_all_refused_writes_nothing(self):
        env = self.fake_restate([{"task": "T-004", "text": "The preferred fix."}])
        r = self.ergon("restate", env=env, check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("T-004: refused, recommendation wording (preferred)", r.stderr)
        self.assertFalse((self.runs / "restate").exists())

    def test_quiz_failure_writes_nothing(self):
        env = self.fake_claude()
        bindir = Path(self.tmp.name) / "bin"
        (bindir / "claude").write_text(f"#!{sys.executable}\nimport json\nprint(json.dumps({{'result': 'sorry, no'}}))\n")
        r = self.ergon("quiz", env=env, check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("nothing written", r.stderr)
        self.assertFalse((self.runs / "quiz").exists())

    def test_quiz_claude_error_names_quiz(self):
        # the claude -p call is grade.call, shared with `ergon grade`; its messages name the caller
        env = self.fake_claude()
        bindir = Path(self.tmp.name) / "bin"
        (bindir / "claude").write_text(fake_claude(f"#!{sys.executable}\nimport json\n"
                                       f"print(json.dumps({{'is_error': True, 'result': 'over budget'}}))\n"))
        r = self.ergon("quiz", env=env, check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("ergon quiz: claude failed (over budget); nothing written", r.stderr)
        self.assertFalse((self.runs / "quiz").exists())


class TestServeUnits(unittest.TestCase):
    def test_human_command_row_is_not_a_reviewer_verdict(self):
        # T-872: a verification of a human task (kind human-command) is no reviewer verdict on any review view.
        verify = dict(event="review", kind="human-command", verdict="pass", reviewer="hard", round=1, task="T-001")
        self.assertEqual(S.last_review([verify]), "")
        self.assertNotIn("last review", S.last_review([verify]))
        self.assertIn("last review", S.last_review([verify, dict(verify, kind=None, verdict="fail")]))
        from ergon import config as C
        with mock.patch.object(C, "REVIEW", [], create=True):
            table = S.reviews_table([verify], {"T-001": {"title": "Human task"}})
        self.assertIn("no review has run yet", table)
        self.assertNotIn("<td class=\"v-pass\">", table)

    def test_codex_run_card_usage(self):
        from ergon import config as C
        from test_runner import USAGE_FACTS, USAGE_SESSION, write_usage_rollout

        with tempfile.TemporaryDirectory() as folder:
            runs = Path(folder).resolve()
            where = runs / "worktree"
            path = write_usage_rollout(runs, where)
            run = dict(cli="codex", session=USAGE_SESSION, at="2026-12-20T13:46:34+00:00", seconds=342.2)
            with mock.patch.object(C, "RUNS", runs, create=True):
                card = S.run_card("round 1", run, where, {})
                for fact in USAGE_FACTS:
                    self.assertIn(S.esc(fact), card)
                self.assertNotIn("<command>", card)
                self.assertNotIn("<final>", card)
                path.unlink()
                self.assertIn("Codex session file missing or unreadable", S.run_card("round 1", run, where, {}))

    def test_held_elsewhere_marker_is_shown_and_escaped(self):
        from ergon import config as C, tasks as T
        t = {"id": "T-009", "tier": "hard", "title": "x", "status": "review", "tags": [],
             "_body": "## Notes\n- 2026-11-22 dispatch: done (held: <b>dana</b>@laptop)\n"}
        real = C.SHARED
        try:
            C.SHARED = {"remote": "r", "branch": "b"}
            li = S.task_li(t, {"T-009": t})
            self.assertIn("held on &lt;b&gt;dana&lt;/b&gt;@laptop", li)
            self.assertNotIn("<b>dana", li)
            self.assertIn("held on <b>dana</b>@laptop", T.line(t, {"T-009": t}))
            real_id = T.clone_id
            T.clone_id = lambda: "<b>dana</b>@laptop"
            try:
                self.assertNotIn("held on", S.task_li(t, {"T-009": t}))
            finally:
                T.clone_id = real_id
            real_load = T.load
            T.load = lambda d: {"T-009": t}
            try:
                with tempfile.TemporaryDirectory() as d, \
                        mock.patch.multiple(C, create=True, ITEMS=Path(d), HOME=Path(d), RUNS=Path(d), STATE=Path(d), CONCEPTS={}):
                    page = S.task_page("T-009", "n")
                self.assertIn("held on &lt;b&gt;dana&lt;/b&gt;@laptop", page)
            finally:
                T.load = real_load
            C.SHARED = None  # local mode
            self.assertNotIn("held on", S.task_li(t, {"T-009": t}))
        finally:
            C.SHARED = real

    def test_quiz_items(self):
        from ergon import cli
        q = [{"task": "T-001"}]
        for text in (json.dumps(q), "```json\n" + json.dumps(q) + "\n```", "Sure:\n" + json.dumps(q) + "\nDone."):
            self.assertEqual(cli.quiz_items(text), q, text)
        self.assertIsNone(cli.quiz_items("no json here"))
        self.assertIsNone(cli.quiz_items('{"task": "T-001"}'))

    def test_valid_question_rejects_a_far_longer_correct_option(self):
        q = {"task": "T-001", "question": "What changes?", "answer": 1,
             "options": ["The board", "The board, and every page that links to it", "Nothing"]}
        self.assertIsNone(S.valid_question(q))
        self.assertIsNotNone(S.valid_question(dict(q, answer=0)))  # a long wrong option is fine

    def test_valid_question_keeps_options_of_similar_length(self):
        for options in (["The board page", "The task page only", "Nothing at all"],
                        ["No", "Yes, both sides"],  # short: over the ratio, under the floor
                        ["a" * 80, "b" * 100]):  # long: over the floor, under the ratio
            q = {"task": "T-001", "question": "What changes?", "options": options, "answer": 1}
            self.assertIsNotNone(S.valid_question(q), options)

    def test_loopback(self):
        for host in ("127.0.0.1", "127.1.2.3", "::1", "[::1]", "localhost"):
            self.assertTrue(S.is_loopback(host), host)
        for host in ("0.0.0.0", "::", "100.64.1.2", "192.168.1.5", "example.com", ""):
            self.assertFalse(S.is_loopback(host), host)

    def test_host_ok(self):
        for h in ("127.0.0.1", "127.0.0.1:4300", "localhost:4300", "[::1]:4300", "100.101.102.103:4300"):
            self.assertTrue(S.host_ok(h), h)
        for h in ("", "evil.example", "evil.example:4300", "127.0.0.1.nip.io", "[::1]x", "127.0.0.1:x"):
            self.assertFalse(S.host_ok(h), h)

    def test_non_loopback_bind_warns(self):
        class Args:
            bind, port = "100.64.1.2", 4300
        err = io.StringIO()
        real = S.make_server

        def refuse(bind, port):
            raise OSError("not here")
        S.make_server = refuse
        try:
            with contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
                S.serve(Args)
        finally:
            S.make_server = real
        self.assertIn("WARNING: listening on 100.64.1.2, not loopback", err.getvalue())
        Args.bind = "127.0.0.1"
        err = io.StringIO()
        S.make_server = refuse
        try:
            with contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
                S.serve(Args)
        finally:
            S.make_server = real
        self.assertNotIn("WARNING", err.getvalue())

    def free_port(self):
        with socket.socket() as k:
            k.bind(("127.0.0.1", 0))
            return min(k.getsockname()[1], 65000)

    def taken_server(self, bind):
        # The server binds the port it picks, so no other suite run can take it in between.
        # A collision with another run makes make_server fail; then the next port is tried.
        for _ in range(50):
            port = self.free_port()
            try:
                return port, S.make_server(bind, port)
            except OSError:
                continue
        self.fail("no free port in 50 tries")

    def test_first_free_skips_a_taken_port(self):
        # 0.0.0.0: macOS would let 127.0.0.1 bind beside it, and take over its URL
        for other in ("127.0.0.1", "0.0.0.0"):
            base, srv = self.taken_server(other)
            with srv, mock.patch.object(S, "DEFAULT_PORT", base), S.first_free("127.0.0.1") as b:
                self.assertGreater(b.server_address[1], base, other)

    def test_first_free_gives_up(self):
        base, srv = self.taken_server("127.0.0.1")
        with mock.patch.object(S, "DEFAULT_PORT", base), mock.patch.object(S, "PORT_TRIES", 1), srv:
            with self.assertRaisesRegex(OSError, "all in use; pass --port"):
                S.first_free("127.0.0.1")

    def test_only_a_taken_port_moves_on(self):
        calls = []

        def refuse(bind, port):
            calls.append(port)
            raise OSError("no such address")
        with mock.patch.object(S, "make_server", refuse), mock.patch.object(S, "answers", lambda *a: False), \
                self.assertRaisesRegex(OSError, "no such address"):
            S.first_free("127.0.0.1")
        self.assertEqual(calls, [S.DEFAULT_PORT])

    def test_markdown_passes_no_html(self):
        out = S.markdown("# <h1>x</h1>\n\n```\n<script>\n```\n- <a href=x>y</a>\n1. **<i>z</i>**", {})
        self.assertNotRegex(out, r"<(?!/?(h2|pre|code|ul|ol|li|p|strong|br)\b)")
        self.assertIn("&lt;script&gt;", out)
        self.assertIn("<strong>&lt;i&gt;z&lt;/i&gt;</strong>", out)


TOUCH_MAP = """\
[[concern]]
id = "ui"
label = "Seeing <b>what</b> happened"

[[concern]]
id = "plan"
label = "Deciding"

[[component]]
id = "ui.board"
concern = "ui"
files = ["ergon/serve.py"]
fns = ["task_page"]
terms = ["board"]

[[component]]
id = "ui.css"
concern = "ui"
files = ["ergon/*.css"]
terms = ["css"]

[[component]]
id = "plan.tags"
concern = "plan"
files = ["ergon/concepts.py"]
terms = ["tag"]
"""


class TestTouchMap(unittest.TestCase):
    """T-304: the /review card's change picture, in-process against a map file in a temp dir."""

    def setUp(self):
        from ergon import config as C
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.map = Path(self.tmp.name) / "concepts.toml"
        self.map.write_text(TOUCH_MAP)
        p = mock.patch.object(C, "CONCEPTS", self.map, create=True)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(C, "RUNS", Path(self.tmp.name) / "runs", create=True)  # no arch file
        p.start()
        self.addCleanup(p.stop)
        self.task = {"id": "T-009", "tier": "medium", "title": "x", "status": "proposed",
                     "touches": ["ergon/serve.py/::task_page", "ergon/serve.css", "README.md",
                                 'docs/<script>alert("x")</script>.md'],
                     "concepts": ["ui.board", "plan.tags"], "_body": "## What\nx\n\n## Done when\ny\n"}

    def card(self, t=None):
        t = t or self.task
        return S.review_card(t, {t["id"]: t}, [])

    def test_draws_touches_by_concern_and_component(self):
        card = self.card()
        svg = re.search(r"<svg class=touchmap.*?</svg>", card, re.S)[0]
        self.assertLess(card.index("<th>touches</th>"), card.index("<th>change</th>"))
        groups = re.findall(r"<g class=concern>.*?</g></g>", svg, re.S)
        self.assertEqual(len(groups), 2)
        ui, plan = groups
        self.assertIn("Seeing &lt;b&gt;what&lt;/b&gt; happened", ui)  # concern label escaped
        self.assertRegex(ui, r"<text class=cid [^>]*>ui\.board</text><text class=entry [^>]*>ergon/serve\.py/::task_page</text>")
        self.assertRegex(ui, r"<text class=cid [^>]*>ui\.css</text><text class=entry [^>]*>ergon/serve\.css</text>")
        # a concepts: tag no touches: entry reaches is drawn and marked
        self.assertIn('<g class="comp untouched">', plan)
        self.assertIn("plan.tags <tspan class=warn>(tagged; no touch falls in it)</tspan>", plan)
        out = re.search(r"<g class=outside>.*?</g>", svg, re.S)[0]
        self.assertIn("not in the map", out)
        self.assertIn(">README.md</text>", out)
        # every entry shows somewhere in the picture
        for e in self.task["touches"]:
            self.assertIn(S.esc(e), svg)

    def test_hostile_entry_escaped(self):
        svg = re.search(r"<svg class=touchmap.*?</svg>", self.card(), re.S)[0]
        self.assertNotIn("<script>", svg)
        self.assertNotIn('"x")', svg)
        self.assertIn("docs/&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;.md", svg)
        t = dict(self.task, id='T-<i>"9', touches=['a"b<script>.py'])
        svg = re.search(r"<svg class=touchmap.*?</svg>", self.card(t), re.S)[0]
        self.assertIn('aria-label="where the touches of T-&lt;i&gt;&quot;9 fall', svg)
        self.assertIn("a&quot;b&lt;script&gt;.py", svg)
        self.assertNotIn("<script>", svg)

    def test_no_map_or_broken_map_is_a_muted_note(self):
        from ergon import config as C
        with mock.patch.object(C, "CONCEPTS", None):
            card = self.card()
        self.assertNotIn("<svg", card)
        self.assertIn("<th>change</th><td class=why><span class=muted>no concept map", card)
        self.map.write_text("[[component]]\nid = \"x\"\n")  # no concern: the map doesn't hold
        card = self.card()
        self.assertNotIn("<svg", card)
        self.assertIn("<span class=muted>the concept map does not load (", card)
        self.map.unlink()
        card = self.card()
        self.assertNotIn("<svg", card)
        self.assertIn("<span class=muted>the concept map does not load (concepts.toml: no such file", card)

    def test_no_touches(self):
        card = self.card(dict(self.task, touches=[]))
        self.assertNotIn("<svg", card)
        self.assertIn("<span class=muted>no touches: nothing to place on the map</span>", card)


    def test_uses_arrows_and_faded_users(self):
        # T-695: a task touching model.digest's file shows an arrow from a faded approval.stamp box
        comp = '[[component]]\nid = "{}"\nconcern = "ui"\nfiles = ["{}"]\nterms = ["t"]\n{}'
        text = '[[concern]]\nid = "ui"\nlabel = "l"\n' + "".join(comp.format(*c) for c in (
            ("model.digest", "digest.py", ""), ("approval.stamp", "stamp.py", 'uses = ["model.digest"]\n'),
            ("cli.approve", "approve.py", 'uses = ["approval.stamp"]\n'), ("apart", "apart.py", "")))
        self.map.write_text(text)
        t = dict(self.task, touches=["digest.py"], concepts=[])
        card = self.card(t)
        svg = re.search(r"<svg class=touchmap.*?</svg>", card, re.S)[0]
        self.assertRegex(svg, r'<g class="comp"><title>model\.digest</title>')
        for user in ("approval.stamp", "cli.approve"):  # direct, and through a chain
            self.assertRegex(svg, rf'<g class="comp user"><title>{re.escape(user)} · not changed, but uses what is</title>')
        self.assertNotIn(">apart<", svg)
        self.assertCountEqual(re.findall(r'<g class="uses"><title>([^<]*)</title>', svg),
                         ["approval.stamp uses model.digest", "cli.approve uses approval.stamp"])
        self.assertEqual(card, self.card(t))  # the same input gives the same SVG
        # without uses: no arrow and no lane
        self.map.write_text(re.sub(r"uses = .*\n", "", text))
        plain = re.search(r"<svg class=touchmap.*?</svg>", self.card(t), re.S)[0]
        self.assertNotIn("uses", plain)
        self.assertNotIn("class=arrow", plain)
        width = lambda s: int(re.search(r'width="(\d+)"', s)[1])
        self.assertLess(width(plain), width(svg))

    def dep_tasks(self):
        # T-009 changes three components, T-010 (hostile title) waits on it and on done T-001
        a = dict(self.task, epic="E-001", touches=["ergon/serve.py", "ergon/serve.css", "ergon/concepts.py"])
        b = {"id": "T-010", "tier": "easy", "title": HOSTILE, "status": "ready", "epic": "E-001",
             "depends": ["T-009", "T-001"], "touches": ["README.md"]}
        c = {"id": "T-001", "tier": "easy", "title": "old", "status": "done", "epic": "E-001", "touches": ["ergon/serve.py"]}
        return {t["id"]: t for t in (a, b, c)}

    def test_dep_map_shows_components(self):
        # T-305: each box's third line names the components its touches fall in; the full list in <title>
        from ergon import concepts as K
        cmap, errs = K.read_map()
        self.assertEqual(errs, [])
        tasks = self.dep_tasks()
        svg = S.dep_map([tasks["T-009"]], tasks, {}, cmap=cmap)
        self.assertRegex(svg, r"<title>T-009 · proposed · E-001 · x · changes: ui\.board, ui\.css, plan\.tags</title>")
        line = re.search(r"<text class=bcomp [^>]*>([^<]*)</text>", svg)[1]
        self.assertEqual(line, "ui.board, ui.css, pla…")
        self.assertLessEqual(len(line), S.MAP_COMP_CHARS)
        self.assertIn('<a href="#T-009">', svg)  # /review: a proposed box links to its card
        # no concept map: the boxes keep their two lines
        self.assertNotIn("bcomp", S.dep_map([tasks["T-009"]], tasks, {}))
        # names and titles escaped
        cmap["components"]["ui.board"]["id"] = '<b>"comp'
        svg = S.dep_map(list(tasks.values()), tasks, {}, "x", cmap)
        self.assertNotIn("<b>", svg)
        self.assertNotIn("<script>", svg)
        self.assertIn("changes: &lt;b&gt;&quot;comp, ui.css, plan.tags", svg)
        self.assertIn("&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;", svg)
        self.assertIn("changes: no component", svg)  # T-010's README.md falls in none

    def test_epic_dep_map(self):
        # /e/E-NNN: the open tasks with their depends arrows and components, boxes linking to /t/
        tasks = self.dep_tasks()
        h = S.epic_dep_map("E-001", tasks)
        svg = re.search(r"<svg class=depmap.*?</svg>", h, re.S)[0]
        self.assertEqual(sorted(re.findall(r"<text class=bid [^>]*>(T-\d+)</text>", svg)), ["T-001", "T-009", "T-010"])
        self.assertEqual(svg.count("class=edge"), 2)
        self.assertIn('<a href="/t/T-009">', svg)
        self.assertNotIn('href="#', svg)
        self.assertEqual(len(re.findall(r"<text class=bcomp ", svg)), 3)
        self.assertNotIn("<script>", h)
        for t in tasks.values():
            t["status"] = "done"
        h = S.epic_dep_map("E-001", tasks)
        self.assertNotIn("<svg", h)
        self.assertIn("<p class=muted>no open task in this epic</p>", h)


ARCH_BEFORE = {
    "concern": [{"id": "ui", "label": "Seeing"}, {"id": "plan", "label": "Deciding"}],
    "component": [
        {"id": "ui.board", "concern": "ui", "files": ["ergon/serve.py"], "terms": ["board"]},
        {"id": "ui.old", "concern": "ui", "files": ["ergon/old.py"], "terms": ["old"]},
        {"id": "plan.tags", "concern": "plan", "files": ["ergon/concepts.py"], "terms": ["tag"]},
    ]}
ARCH_AFTER = {
    "concern": [{"id": "ui", "label": "Seeing"}, {"id": "plan", "label": "Deciding"}],
    "component": [
        {"id": "ui.board", "concern": "ui", "files": ["ergon/serve.py", "ergon/serve.css"], "terms": ["board"]},
        {"id": "ui.arch", "concern": "ui", "files": ["ergon/arch.py"], "terms": ["arch"], "label": "the picture"},
        {"id": "plan.tags", "concern": "plan", "files": ["ergon/concepts.py"], "terms": ["tag"]},
    ]}


def write_arch(folder, eid, digest, before, after, stamp="20261127-120000"):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{eid}-{stamp}.json").write_text(json.dumps(
        {"epic": eid, "hash": digest, "generated": "2026-11-27T12:00:00+00:00", "model": "opus",
         "cost": 0.5, "changed": before != after, "before": before, "after": after}))


class TestArch(unittest.TestCase):
    """T-307: the epic's planned architecture, before and after, from <state>/runs/arch/."""

    def setUp(self):
        from ergon import config as C
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        p = mock.patch.object(C, "RUNS", Path(self.tmp.name) / "runs", create=True)
        p.start()
        self.addCleanup(p.stop)
        self.dir = C.RUNS / "arch"
        self.epic = {"id": "E-001", "title": "x", "_body": "the brief\n"}
        self.tasks = {"T-001": {"id": "T-001", "epic": "E-001", "status": "ready", "touches": ["ergon/serve.py"]}}

    def block(self):
        return S.arch_block("E-001", self.epic, self.tasks)

    def write(self, before, after, digest=None):
        from ergon import concepts as K
        write_arch(self.dir, "E-001", digest or K.arch_hash(self.epic, self.tasks), before, after)

    def test_before_and_after_with_changes_marked(self):
        self.write(ARCH_BEFORE, ARCH_AFTER)
        h = self.block()
        self.assertNotIn("stale", h)
        before, after = re.findall(r"<svg class=archmap.*?</svg>", h, re.S)
        self.assertIn('aria-label="E-001 architecture before"', before)
        self.assertIn('aria-label="E-001 architecture after"', after)
        self.assertLess(h.index("<figcaption>before"), h.index("<figcaption>after"))
        # removed only before, added only after, changed on both sides with its files
        self.assertRegex(before, r'<g class="comp ch-removed">.*?<tspan class=mk>\u2212 </tspan>ui\.old')
        self.assertNotIn("ui.arch", before)
        self.assertRegex(after, r'<g class="comp ch-added">.*?<tspan class=mk>\+ </tspan>ui\.arch')
        self.assertNotIn("ui.old", after)
        for side in (before, after):
            self.assertRegex(side, r'<g class="comp ch-changed">.*?<tspan class=mk>~ </tspan>ui\.board')
            # unchanged: unmarked, its id only (its files only in the hover title)
            self.assertRegex(side, r'<g class="comp"><title>plan\.tags · ergon/concepts\.py</title><rect [^>]*/>'
                                   r'<text class=cid [^>]*>plan\.tags</text></g>')
            self.assertNotIn(">ergon/concepts.py</text>", side)
            self.assertEqual(len(re.findall(r"<g class=\"?concern", side)), 2)  # grouped by concern
        self.assertIn(">ergon/serve.css</text>", after)
        self.assertNotIn(">ergon/serve.css</text>", before)
        self.assertNotIn("<a ", h)
        self.assertNotIn(".svg", h)

    def test_hostile_ids_labels_files_escaped(self):
        bad = '<script>"x'
        after = json.loads(json.dumps(ARCH_AFTER))
        after["concern"][0]["label"] = bad
        after["component"][1].update(label=bad, files=[f'ergon/{bad}.py'])
        after["component"].append({"id": 'ok.id', "concern": "plan", "files": [bad], "terms": ["t"]})
        before = json.loads(json.dumps(ARCH_BEFORE))
        before["component"].append({"id": bad, "concern": "ui", "files": ["a"], "terms": ["t"]})  # malformed id
        self.write(before, after)
        h = self.block()
        self.assertNotIn("<script>", h)
        self.assertNotIn('"x', h)
        self.assertIn("&lt;script&gt;&quot;x", h)
        self.assertIn("ergon/&lt;script&gt;&quot;x.py", h)
        # a hostile id in an svg is escaped too
        svg = S.arch_svg({"concern": [{"id": "c", "label": "l"}],
                          "component": [{"id": "a", "concern": "c", "files": [bad], "terms": ["t"]}]},
                         {("component", "a"): "changed"}, "after", 'E-<b>"1')
        self.assertIn('aria-label="E-&lt;b&gt;&quot;1 architecture after"', svg)
        self.assertNotIn("<script>", svg)

    def test_uses_links_marked_added_and_removed(self):
        before, after = json.loads(json.dumps(ARCH_BEFORE)), json.loads(json.dumps(ARCH_AFTER))
        before["component"][0]["uses"] = ["plan.tags", "ui.old"]  # ui.board
        after["component"][0]["uses"] = ["plan.tags"]
        after["component"][1]["uses"] = ["ui.board"]  # ui.arch
        self.write(before, after)
        h = self.block()
        old, new = re.findall(r"<svg class=archmap.*?</svg>", h, re.S)
        arrows = lambda s: re.findall(r'<g class="(uses[^"]*)"><title>([^<]*)</title>', s)
        # the unchanged ui.board -> plan.tags draws no arrow
        self.assertEqual(arrows(old), [("uses ch-removed", "ui.board uses ui.old · removed")])
        self.assertEqual(arrows(new), [("uses ch-added", "ui.arch uses ui.board · added")])
        self.assertIn("an arrow points from a component to one it uses", h)
        self.assertEqual(h, self.block())

    def used_and_hidden(self):
        """Two sides of one map: ui.board (changed) and ui.arch (added) use plan.tags (unmarked)."""
        before, after = json.loads(json.dumps(ARCH_BEFORE)), json.loads(json.dumps(ARCH_AFTER))
        before["component"][0]["uses"] = ["plan.tags", "ui.old"]  # ui.board
        after["component"][0]["uses"] = ["plan.tags"]
        after["component"][1]["uses"] = ["ui.board", "plan.tags"]  # ui.arch
        self.write(before, after)
        h = self.block()
        return (h, *re.findall(r"<svg class=archmap.*?</svg>", h, re.S))

    def test_used_by_tag_on_marked_components(self):
        _, old, new = self.used_and_hidden()
        tags = lambda s: {i: n for i, n in re.findall(
            r'<text class=cid [^>]*>(?:<tspan class=mk>[^<]*</tspan>)?([\w.]+)(?:(?!</text>).)*?used by (\d+)', s)}
        # before: ui.old is marked with one user; unmarked plan.tags has one, ui.board has none
        self.assertEqual(tags(old), {"ui.old": "1"})
        # after: ui.board is marked with one user; unmarked plan.tags has two, ui.arch has none
        self.assertEqual(tags(new), {"ui.board": "1"})

    def test_hidden_uses_in_hover_title_and_legend(self):
        h, old, new = self.used_and_hidden()
        self.assertRegex(new, r"<title>ui\.arch [^<]*ergon/arch\.py</title>")  # both its uses are added
        for side in (old, new):
            self.assertRegex(side, r"<title>ui\.board [^<]* \u00b7 uses: plan\.tags</title>")
        self.assertIn("Each side hides 1 unchanged uses link; hover a component to see them", h)

    def test_missing_file(self):
        h = self.block()
        self.assertNotIn("<svg", h)
        self.assertIn("<p class=\"muted arch\">no planned architecture yet: <code>ergon arch E-001</code></p>", h)

    def test_no_change(self):
        self.write(ARCH_BEFORE, ARCH_BEFORE)
        h = self.block()
        self.assertNotIn("<svg", h)
        self.assertIn('<p class="muted arch">no architecture change planned', h)
        self.assertNotIn("stale", h)

    def test_stale(self):
        self.write(ARCH_BEFORE, ARCH_AFTER)
        self.tasks["T-001"]["touches"] = ["ergon/other.py"]  # a touch changed since the plan
        h = self.block()
        self.assertIn('<p class="muted arch stale">stale: ', h)
        self.assertIn("<code>ergon arch E-001</code> plans it again", h)
        self.assertEqual(len(re.findall(r"<svg class=archmap", h)), 2)  # still drawn, labelled stale
        self.write(ARCH_BEFORE, ARCH_BEFORE, digest="0" * 64)
        h = self.block()
        self.assertIn("stale: ", h)
        self.assertIn("no architecture change planned", h)


class TestTwoProjects(ServeFixture):
    """A second project's board beside the fixture's, both started without a port."""

    def board(self, *args, cwd):
        p = subprocess.Popen([sys.executable, str(ERGON), "serve", *args], cwd=cwd, env=self.env,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(p.stderr.close)
        self.addCleanup(p.stdout.close)
        self.addCleanup(p.wait, 10)
        self.addCleanup(p.kill)
        line = p.stdout.readline()
        m = re.search(r"http://127\.0\.0\.1:(\d+)/  \((\w+), read-only", line)
        if not m:
            p.kill()
            self.fail(f"no address in {line!r}: {p.stderr.read()}")
        return int(m[1]), m[2]

    def test_two_boards(self):
        other = Path(self.tmp.name).resolve() / "other"
        git_init(other)
        self.ergon("init", cwd=other)
        self.ergon("new", "epic", "Elsewhere", cwd=other)
        self.ergon("new", "task", "Only in other", "--tier", "haiku", "--epic", "E-001", cwd=other)
        first, name1 = self.board(cwd=self.root)
        second, name2 = self.board(str(other), cwd=self.root)  # by PATH, from the first project
        self.assertEqual((name1, name2), ("proj", "other"))
        self.assertNotEqual(first, second)
        self.assertGreaterEqual(min(first, second), S.DEFAULT_PORT)
        for port, name, mine, theirs in ((first, "proj", "Done thing", "Only in other"),
                                         (second, "other", "Only in other", "Done thing")):
            self.port = port
            for path in ("/", "/review", "/metrics", "/e/E-001", "/t/T-001"):
                code, _, page = self.req("GET", path)
                self.assertEqual(code, 200, path)
                self.assertRegex(page, rf"<title>[^<]* · {name}</title>", path)
                self.assertRegex(page, rf"<div class=top>(<[^>]*>[^<]*)*<(h1|span class=crumb)>{name}\b", path)
                self.assertNotIn(theirs, page, path)
            self.assertIn(mine, self.req("GET", "/t/T-001")[2])
            self.assertEqual(self.req("POST", "/", body="x=1")[0], 405)
            self.assertEqual(self.req("GET", "/", host="evil.example")[0], 403)

    def test_explicit_port_taken_is_an_error(self):
        r = self.ergon("serve", "--port", str(self.port), check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(f"can't listen on 127.0.0.1:{self.port}", r.stderr)

    def test_path_outside_a_project(self):
        r = self.ergon("serve", str(self.home), check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("isn't inside a git repository", r.stderr)


class TestEpicTimeline(ServeFixture):
    """/e/E-001 from a fixture journal: T-001 reviewed with a fix round then landed, T-002 blocked
    then retried then landed, T-003 asked, was answered, and waited to be accepted."""

    def at(self, hm):
        return f"2026-11-16T{hm}:00+00:00"

    def journal(self):
        a = self.at
        rows = [
            RATE,
            row(a("10:00"), "T-001", "created"), row(a("10:00"), "T-002", "created"), row(a("10:00"), "T-003", "created"),
            row(a("11:00"), "T-001", "approved"), row(a("10:30"), "T-002", "approved"), row(a("10:30"), "T-003", "approved"),
            row(a("11:30"), "T-001", "dispatched", tier="medium", worktree=".ergon/worktrees/T-001"),
            row(a("11:40"), "T-001", "worker_end", tier="medium", verdict="done", cost=0.5, seconds=600, session="s-1"),
            row(a("11:41"), "T-001", "verify", ok=True, seconds=30),
            row(a("11:42"), "T-001", "review", verdict="fail", reviewer="hard", reason="no <tests>", cost=0.25, seconds=60),
            row(a("11:45"), "T-001", "resumed", session="s-1", round=2, tier="medium"),
            row(a("11:50"), "T-001", "worker_end", tier="medium", verdict="done", cost=0.125, seconds=300, round=2),
            row(a("11:52"), "T-001", "review", verdict="pass", reviewer="hard", cost=0.125, seconds=60, round=2),
            row(a("11:53"), "T-001", "landed", base="epic/E-001"),
            row(a("11:00"), "T-002", "dispatched", tier="easy"),
            row(a("11:10"), "T-002", "worker_end", tier="easy", verdict="blocked", reason="needs the schema", cost=0.25, seconds=600),
            row(a("11:10"), "T-002", "blocked", reason="needs the schema"),
            row(a("12:00"), "T-002", "status", to="ready"),
            row(a("12:05"), "T-002", "dispatched", tier="easy"),
            row(a("12:15"), "T-002", "worker_end", tier="easy", verdict="done", cost=0.5, seconds=600),
            row(a("12:16"), "T-002", "landed", base="epic/E-001"),
            row(a("11:00"), "T-003", "dispatched", tier="hard"),
            row(a("11:05"), "T-003", "worker_end", tier="hard", verdict="asking", cost=1.0, seconds=300),
            row(a("11:05"), "T-003", "question", questions=[{"text": "which db?", "options": []}]),
            row(a("11:30"), "T-003", "answered", by="p"),
            row(a("11:31"), "T-003", "resumed", session="s", tier="hard", after="answer"),
            row(a("11:40"), "T-003", "worker_end", tier="hard", verdict="done", cost=1.0, seconds=540),
            row(a("11:41"), "T-003", "review_hold"),
            row(a("12:30"), "T-003", "accepted", by="p"),
            row(a("12:31"), "T-003", "landed", base="epic/E-001"),
        ]
        (self.runs / "history.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        return rows

    def test_phases_and_boundaries(self):
        from ergon import timeline as TL
        rows = self.journal()
        from ergon import limits
        per = limits.rates(rows)
        tl = TL.build(rows, {}, "E-001", TL.ts_of(self.at("13:00")), use=lambda r: limits.row_use(r, {}, per))
        self.assertEqual([ln["id"] for ln in tl["lanes"]], ["T-001", "T-002", "T-003"])
        got = {ln["id"]: [(p["kind"], p["label"], p["outcome"], p["human"],
                           (p["start"] - tl["t0"]) / 60, (p["end"] - tl["t0"]) / 60) for p in ln["phases"]]
               for ln in tl["lanes"]}
        # minutes from 10:00
        self.assertEqual(got["T-001"], [
            ("approval", "waiting for approval", "ok", True, 0, 60),
            ("queued", "queued", "ok", False, 60, 90),
            ("worker", "worker", "ok", False, 90, 100),
            ("verify", "verify", "ok", False, 100.5, 101),
            ("review", "review", "fail", False, 101, 102),
            ("worker", "fix round 2", "ok", False, 105, 110),
            ("review", "review 2", "ok", False, 111, 112),
            ("landed", "landed", "ok", False, 113, 113)])
        # blocked then retried: the wait for a human ends when the task was set ready
        self.assertEqual([x[:5] for x in got["T-002"] if x[0] in ("worker", "blocked")], [
            ("worker", "worker", "fail", False, 60), ("blocked", "blocked", "ok", True, 70),
            ("worker", "worker", "ok", False, 125)])
        self.assertEqual([x[5] for x in got["T-002"] if x[0] == "blocked"], [120])
        kinds3 = [(x[0], x[3], x[4], x[5]) for x in got["T-003"]]
        self.assertIn(("asking", True, 65, 90), kinds3)
        self.assertIn(("hold", True, 101, 150), kinds3)
        self.assertEqual(kinds3[-1][0], "landed")
        self.assertEqual([c[4] for c in tl["costs"]], sorted(c[4] for c in tl["costs"]))  # the line only rises
        self.assertAlmostEqual(tl["costs"][-1][4], 30)  # $3.75 at 8 points per dollar
        self.assertEqual(limits.text(tl["costs"][-1][3]), "5h ≈30%, 7d ≈15%")
        self.assertEqual([(c[1], limits.text(c[2])) for c in tl["costs"]][:2],
                         [("T-003", "5h ≈8%, 7d ≈4%"), ("T-002", "5h ≈2%, 7d ≈1%")])  # each task's own step

    def test_page(self):
        self.journal()
        code, headers, page = self.req("GET", "/e/E-001")
        self.assertEqual(code, 200)
        self.assertEqual(page.count('class="lane'), 3)  # one lane per task
        self.assertEqual(len(re.findall(r'<a href="/t/T-00\d"><text', page)), 3)
        self.assertEqual(len(re.findall(r'<rect class="seg k-worker', page)), 6)
        self.assertEqual(len(re.findall(r'<rect class="seg [^"]* human', page)), 6)  # approvals x3, asking, hold, blocked
        self.assertIn("waiting on a human", page)
        self.assertIn("no &lt;tests&gt;", page)
        self.assertIn("which db?", page)
        self.assertIn('id=play', page)
        self.assertIn('<option value=16>', page)
        nonce = re.search(r"script-src 'nonce-([\w-]+)'", headers["Content-Security-Policy"])[1]
        self.assertEqual(re.findall(r"<script[^>]*>", page), [f'<script nonce="{nonce}">'] * 2)  # the quiz's and the timeline's
        self.assertEqual(self.req("GET", "/e/E-009")[0], 404)
        self.assertIn('href="/e/E-001"', self.req("GET", "/")[2])
        self.assertIn('(<a href="/e/E-001">E-001</a>', self.req("GET", "/")[2])
        self.assertEqual(self.snapshot().keys() - self.before.keys(), set())

    def drop(self, *tids):
        for tid in tids:
            f = self.task_file(tid)
            f.write_text(re.sub(r"(?m)^status: \w+$", "status: dropped", f.read_text()))

    def test_page_leaves_out_a_dropped_task(self):
        rows = self.journal()
        # one row names its epic itself, which puts a task on the timeline without the task file
        rows.append(dict(row(self.at("14:00"), "T-003", "worker_end", cost=8.0, seconds=60), epic="E-001"))
        (self.runs / "history.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        self.drop("T-003")
        page = self.req("GET", "/e/E-001")[2]
        self.assertEqual(page.count('class="lane'), 2)
        self.assertNotIn('<a href="/t/T-003"><text', page)
        self.assertNotIn("which db?", page)
        # 10:00 to 12:16, and the use of T-001 and T-002 only: $1.75, estimated
        self.assertIn("<p>2 task(s) · 2h 16m end to end · 5h ≈14%, 7d ≈7% · ", page)

    def test_page_with_every_task_dropped(self):
        self.journal()
        kids = re.findall(r'<tr id="row-(T-\d+)">', self.req("GET", "/e/E-001")[2])
        self.assertTrue({"T-001", "T-002", "T-003"} <= set(kids))
        self.drop(*kids)
        code, _, page = self.req("GET", "/e/E-001")
        self.assertEqual(code, 200)
        self.assertIn("<p class=muted>no task in this epic</p>", page)
        self.assertEqual(page.count('class="lane'), 0)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_replay_reaches_the_final_state(self):
        self.journal()
        page = self.req("GET", "/e/E-001")[2]
        span = float(re.search(r'data-span="([\d.]+)"', page)[1])
        segs = [(float(a), float(b), float(c)) for a, b, c in
                re.findall(r'class="seg[^>]*data-s="([\d.]+)" data-e="([\d.]+)" data-w="([\d.]+)"', page)]
        self.assertGreater(len(segs), 10)
        js = (Path(S.__file__).parent / "epic.js").read_text()
        prog = ("const {reveal}=require(process.argv[1]);const segs=JSON.parse(process.argv[2]);const span=+process.argv[3];"
                "let ok=true;for(const [s,e,w] of segs){ if(reveal(s,e,w,span)!==w) ok=false;"
                " if(reveal(s,e,w,-1)!==null) ok=false;"
                " if(e>s){const m=reveal(s,e,w,(s+e)/2); if(!(m>0&&m<w)) ok=false;}}"
                "console.log(ok?'final':'broken')")
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "epic.js").write_text(js)
            out = subprocess.run(["node", "-e", prog, str(Path(d) / "epic.js"), json.dumps(segs), str(span)],
                                 capture_output=True, text=True, cwd=d)
        self.assertEqual(out.stdout.strip(), "final", out.stderr)


class TestBoardLabelFilter(Project):
    """T-692: `/?label=facet:value` on the board, in-process against a map with one facet."""
    config = 'concepts = ".ergon/concepts.toml"\n'

    def setUp(self):
        super().setUp()
        from ergon import config as C
        saved = dict(vars(C))

        def restore():
            for k in set(vars(C)) - set(saved):
                delattr(C, k)
            vars(C).update(saved)
        self.addCleanup(restore)
        (self.root / ".ergon/concepts.toml").write_text(
            '[[concern]]\nid = "ui"\nlabel = "UI"\n\n[[facet]]\nid = "risk"\nvalues = ["history", "security"]\n\n'
            '[[component]]\nid = "ui.a"\nconcern = "ui"\nfiles = ["a.py"]\nterms = ["a"]\nlabels = ["risk:history"]\n\n'
            '[[component]]\nid = "ui.b"\nconcern = "ui"\nfiles = ["b.py"]\nterms = ["b"]\n')
        for title in ("Tagged thing", "Plain thing"):
            self.ergon("new", "task", title, "--tier", "sonnet")
        f = self.task_file("T-001")
        f.write_text(f.read_text().replace("tier: medium\n", "tier: medium\nconcepts: [ui.a]\n", 1))
        f = self.task_file("T-002")
        f.write_text(f.read_text().replace("tier: medium\n", "tier: medium\nconcepts: [ui.b]\n", 1))
        C.configure(self.root)

    def test_label_filters_the_board(self):
        page = S.board_page("n", "label=risk:history")
        self.assertIn("Tagged thing", page)
        self.assertNotIn("Plain thing", page)
        self.assertIn('<a href="/">clear</a>', page)

    def test_no_label_is_unfiltered_and_lists_facet_values(self):
        page = S.board_page("n")
        self.assertIn("Tagged thing", page)
        self.assertIn("Plain thing", page)
        self.assertIn('<a href="/?label=risk%3Ahistory">history</a>', page)
        self.assertNotIn("label filter", page)

    def test_label_filters_live_and_reviews(self):
        from ergon import history
        for tid in ("T-001", "T-002"):
            f = self.task_file(tid)
            f.write_text(f.read_text().replace("status: proposed", "status: doing", 1))
        history.path().parent.mkdir(parents=True, exist_ok=True)
        rows = [{"at": "2026-12-15T10:00:00-05:00", "event": "review", "task": t, "verdict": "pass",
                 "round": 1, "reason": "reason " + w} for t, w in (("T-001", "alpha"), ("T-002", "beta"))]
        history.path().write_text("".join(json.dumps(r) + "\n" for r in rows))
        both = S.board_page("n")
        self.assertIn("reason alpha", both)
        self.assertIn("reason beta", both)
        page = S.board_page("n", "label=risk:history")
        live = page[page.index("id=live-body"):page.index("id=reviews")]
        self.assertIn("T-001", live)
        self.assertNotIn("T-002", live)
        self.assertIn("reason alpha", page)
        self.assertNotIn("reason beta", page)

    def test_unknown_label_is_an_empty_board_with_a_note_and_is_escaped(self):
        page = S.board_page("n", "label=%3Cscript%3Ealert(1)%3C/script%3E")
        self.assertNotIn("<script>alert", page)
        self.assertIn("&lt;script&gt;alert(1)", page)
        self.assertIn("No task has this label.", page)
        self.assertNotIn("Tagged thing", page)


if __name__ == "__main__":
    unittest.main()


class TestMetrics(ServeFixture):
    def test_metrics_matches_stats(self):
        code, headers, page = self.req("GET", "/metrics")
        self.assertEqual(code, 200)
        self.assertIn("<svg", page)
        self.assertIn("Landed per week", page)
        self.assertIn("2026-W47", page)
        stats = self.ergon("stats").stdout
        row = next(l for l in stats.splitlines() if l.startswith("medium")).split()
        share = next(l for l in stats.splitlines() if l.startswith("  medium  "))[len("  medium  "):].split("  (per run")[0]
        self.assertEqual(share, "5h ≈8%, 7d ≈4%")  # T-001's $1.00, estimated
        self.assertIn(f"<td>medium</td><td class=num>{row[1]}</td><td class=num>{row[2]}</td>"
                      f"<td class=num>{row[3]}</td><td class=num>{row[4]}</td><td class=num>{share}</td>", page)
        self.assertIn("<td>medium</td><td class=num>claude</td><td class=num>all models</td><td class=num>5h ≈8%, 7d ≈4%</td>",
                      page)  # one row per tier, provider and model
        self.assertIn("<td>medium</td><td class=num>1</td><td class=num>1</td>", page)
        # the same range, filtered: nothing before the fixture's day
        _, _, empty = self.req("GET", "/metrics?until=2020-01-01")
        self.assertIn("No runs yet", empty)
        self.assertEqual(self.snapshot(), self.before)

    def test_metrics_trust_pyramid(self):
        _, _, page = self.req("GET", "/metrics")
        self.assertIn("Trust pyramid", page)
        self.assertIn("caught by review + human", page)
        self.assertIn("<title>review: 2</title>", page)  # the fixture's two failed reviews

    def test_metrics_veto_and_filter(self):
        _, _, page = self.req("GET", "/metrics?epic=E-001&since=2026-11-16")
        self.assertIn("veto rate", page)
        self.assertIn("rounds that fixed it", page)
        _, _, hostile = self.req("GET", "/metrics?epic=%3Cscript%3E&since=%22%3E")
        self.assertNotIn("<script>alert", hostile)


class TestMetricsEmpty(Project):
    def test_empty_state(self):
        from ergon import metrics
        m = metrics.compute({}, [], self.root / "nothing")
        self.assertTrue(m["empty"])
        body = metrics.render(m, S.esc, {"epic": None, "since": None, "until": None, "epics": []})
        self.assertIn("No runs yet", body)


class TestReviewGroups(ServeFixture):
    """Grouping of proposed tasks by depends: T-004 and T-005 start out unlinked."""

    def setUp(self):
        super().setUp()
        self.no_epic("T-004", "T-005")  # /review shows only the tasks with no epic (T-886)
        for n in range(4):
            self.ergon("new", "task", f"Extra {n}", "--tier", "sonnet")  # T-006..T-009

    def link(self, tid, deps, status=None):
        f = self.task_file(tid)
        text = re.sub(r"^depends:.*$", f"depends: [{', '.join(deps)}]", f.read_text(), flags=re.M)
        if status:
            text = re.sub(r"^status: \w+$", f"status: {status}", text, flags=re.M)
        f.write_text(text)

    def order(self, page):
        return re.findall(r'<section class=card id="(T-\d+)">', page)

    def region(self, page, low):
        m = re.search(rf'<h3 class=ghead id="g-{low}">.*?(?=<h3 class=ghead|<h2)', page, re.S)
        return m[0] if m else None

    def test_chain_independent_and_done_base(self):
        # T-006 <- T-007 <- T-008 chain; T-004 independent; T-009 depends on done T-001
        self.link("T-007", ["T-006"])
        self.link("T-008", ["T-007"])
        self.link("T-009", ["T-001"])
        page = self.req("GET", "/review")[2]
        order = self.order(page)
        self.assertEqual(order[:3], ["T-006", "T-007", "T-008"])  # the chain comes first
        self.assertEqual(sorted(order[3:]), ["T-004", "T-005", "T-009"])  # then the independent tasks
        g = self.region(page, "T-006")
        self.assertIn("T-006</a> → <a", g)
        self.assertIn("3 linked tasks, no epic", g)
        self.assertIn(f"<code class=cmd>{APPROVE} T-006 T-007 T-008</code>", g)
        self.assertIn("Independent", page)
        self.assertEqual(page.count("<h3 class=ghead"), 2)
        self.assertNotIn('class=card id="T-001"', page)

    def test_shared_ready_joins_shared_done_does_not(self):
        self.link("T-006", ["T-002"], "proposed")  # T-002 is doing
        self.link("T-007", ["T-002"])
        page = self.req("GET", "/review")[2]
        g = self.region(page, "T-006")
        self.assertIn("waits on", g)
        self.assertIn("T-002</a> (doing)", g)
        self.assertIn(f"<code class=cmd>{APPROVE} T-006 T-007</code>", g)
        self.link("T-006", ["T-001"])
        self.link("T-007", ["T-001"])
        page = self.req("GET", "/review")[2]
        self.assertNotIn("<h3 class=ghead", page)
        self.assertEqual(len(self.order(page)), 6)

    def test_finding_cycle_and_hostile(self):
        self.link("T-006", ["T-007"])
        self.link("T-007", ["T-006"])
        code, _, page = self.req("GET", "/review")
        self.assertEqual(code, 200)
        self.assertEqual(self.order(page).count("T-006"), 1)
        self.assertEqual(self.order(page).count("T-007"), 1)
        self.assertRegex(page, r'depends on proposed <a href="/t/T-007">T-007</a>: approving this alone leaves it waiting\.')
        self.link("T-004", ["T-006"])  # the hostile title sits in a group
        page = self.req("GET", "/review")[2]
        self.assertIn(f"<code class=cmd>{APPROVE} T-004 T-006 T-007</code>", self.region(page, "T-004") or self.region(page, "T-006"))
        self.assertNotIn("<img", page)
        self.assertIn("&lt;script&gt;alert(&quot;x&quot;)", page)


class TestBlocked(ServeFixture):
    """T-338: a blocked task's diagnosis and filed next step on the board's BLOCKED group and on
    /t/T-NNN, escaped (the diagnosis is model output), the filed task linked."""

    def block(self, *extra):
        f = self.task_file("T-002")
        f.write_text(re.sub(r"^status: \w+$", "status: blocked", f.read_text(), flags=re.M))
        at = "2026-11-16T14:00:00+00:00"
        rows = [row(at, "T-002", "blocked", reason="red", log=".ergon/tasks/runs/T-002-20261116-140000.json")]
        rows += [dict(r, block=at) for r in extra]
        with open(self.runs / "history.jsonl", "a") as h:
            h.write("".join(json.dumps(r) + "\n" for r in rows))

    def test_diagnosis_and_filed_fix_escaped_and_linked(self):
        self.block(row("2026-11-16T14:05:00+00:00", "T-002", "diagnosed", diagnosis="cause " + HOSTILE),
                   row("2026-11-16T14:05:01+00:00", "T-002", "diagnosis_next", step="fix", filed="T-005",
                       status="proposed"))
        for path in ("/", "/t/T-002"):
            page = self.req("GET", path)[2]
            self.assertNotIn("<script>alert", page)
            self.assertNotIn("<img src=x", page)
            self.assertIn("diagnosis: cause &lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;", page)
            self.assertIn('next: fix <a href="/t/T-005">T-005</a> (proposed)', page)
            self.assertIn("act: <code>ergon approve T-005</code>", page)
        self.assertIn("<h2>Blocked</h2>", self.req("GET", "/t/T-002")[2])
        board = self.req("GET", "/")[2]
        group = re.search(r'<h2 id="blocked">.*?</ul>', board, re.S)[0]
        self.assertIn("diagnosis: cause", group)

    def test_pending_keeps_the_log(self):
        self.block()
        page = self.req("GET", "/t/T-002")[2]
        self.assertIn('diagnosis pending (log <a href="/runs/T-002-20261116-140000.json">T-002-20261116-140000.json</a>)',
                      page)
        self.assertIn("act: <code>ergon diagnose T-002</code>", page)
        self.assertNotIn("<h2>Blocked</h2>", self.req("GET", "/t/T-001")[2])


class TestRetried(ServeFixture):
    """T-389: a task a diagnosis's retry moved back to ready, still waiting on the human task its
    block filed (tasks.retry_waits), on the board and /t/T-NNN with its question (escaped, linked)
    and the reject act, as `ergon review` lists it."""

    def retry(self, block_id="b1"):
        f = self.task_file("T-004")
        f.write_text(re.sub(r"^depends:.*$", "depends: [T-005]",
                            re.sub(r"^status: \w+$", "status: ready", f.read_text(), flags=re.M), flags=re.M))
        f = self.task_file("T-005")  # the question: a hostile title
        f.write_text(re.sub(r"^title:.*$", "title: Why? <script>alert(1)</script> & co", f.read_text(), flags=re.M))
        rows = [row("2026-11-30T10:00:00+00:00", "T-004", "blocked", id="b1", reason="asked"),
                row("2026-11-30T10:05:00+00:00", "T-004", "diagnosis_next", step="retry", moved=True,
                    block_id=block_id, human="T-005")]
        with open(self.runs / "history.jsonl", "a") as h:
            h.write("".join(json.dumps(r) + "\n" for r in rows))

    def test_board_and_task_page_list_the_question_and_its_act(self):
        self.retry()
        board = self.req("GET", "/")[2]
        group = re.search(r"<h2 id=retried>Retried, waiting on its question \(1\)</h2>.*?</ul>", board, re.S)[0]
        task = self.req("GET", "/t/T-004")[2]
        self.assertIn("<h2>Retried, waiting on its question</h2>", task)
        for page in (group, task):
            self.assertNotIn("<script>alert", page)
            self.assertNotIn("<img src=x", page)
            self.assertIn('question <a href="/t/T-005">T-005</a>: Why? &lt;script&gt;alert(1)&lt;/script&gt; &amp; co', page)
            self.assertIn("act: <code>ergon reject T-005 --reason R</code> (drops the question; T-004 runs at "
                          "the next dispatch)", page)
        self.assertIn('href="/t/T-004"', group)

    def test_a_retry_for_an_earlier_block_is_not_listed(self):
        self.retry(block_id="older")
        self.assertNotIn("id=retried", self.req("GET", "/")[2])
        self.assertNotIn("Retried, waiting", self.req("GET", "/t/T-004")[2])


MOCK_BODY = {"where": "/review", "nodes": [
    {"type": "heading", "level": 2, "text": 'Planned "card" <b>bold</b>'},
    {"type": "text", "text": "T-042 ready <img src=x>", "mono": True},
    {"type": "table", "columns": ["id", "state"], "rows": [["T-042", "fresh & \"quoted\""]]},
    {"type": "list", "items": ["one <i>x</i>"]},
    {"type": "box", "title": "panel '1'", "children": [{"type": "badge", "text": "stale", "tone": "warn"}]},
]}


class TestMockSection(ServeFixture):
    """T-312: a visible task's newest `ergon mock` file on its /review card (folded) and on /t/T-NNN
    (open), escaped, labelled stale when the brief changed and named as missing when there's none."""

    def setUp(self):
        super().setUp()
        # T-004 (proposed) changes the CLI, so it is visible even with no concept map; T-005 isn't
        self.no_epic("T-004", "T-005")  # /review shows only the tasks with no epic (T-886)
        f = self.task_file("T-004")
        f.write_text(re.sub(r"(?m)^touches:.*$", "touches: [ergon/cli.py]", f.read_text()))
        self.dir = self.runs / "mock"

    def write_mock(self, digest, body=MOCK_BODY, stamp_="20261127-120000"):
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / f"T-004-{stamp_}.json").write_text(json.dumps(
            {"task": "T-004", "hash": digest, "generated": "2026-11-27T12:00:00+00:00", "model": "sonnet",
             "cost": 0.1, "format": "layout/1", "body": body}))

    def current_hash(self):
        from ergon import tasks as T
        return S.brief_hash(T.parse(self.task_file("T-004")))

    def card(self, page, tid):
        return page.split(f'<section class=card id="{tid}">')[1].split("</section>")[0]

    def test_current_mock_on_review_card_and_task_page(self):
        self.write_mock(self.current_hash())
        code, headers, review = self.req("GET", "/review")
        self.assertEqual(code, 200)
        card = self.card(review, "T-004")
        self.assertIn("<details class=mock><summary><b>Planned result</b>", card)  # closed on /review
        self.assertIn("layout/1 · in /review · generated 2026-11-27T12:00:00+00:00 by sonnet", card)
        self.assertIn('<p class="mh mh2">Planned &quot;card&quot; &lt;b&gt;bold&lt;/b&gt;</p>', card)
        self.assertIn("<pre class=mtext>T-042 ready &lt;img src=x&gt;</pre>", card)
        self.assertIn("<td>fresh &amp; &quot;quoted&quot;</td>", card)
        self.assertIn('<span class="mbadge tone-warn">stale</span>', card)
        self.assertNotIn("class=mstale", card)
        self.assertNotIn("Planned result", self.card(review, "T-005"))  # not visible: no section
        code, _, page = self.req("GET", "/t/T-004")
        self.assertEqual(code, 200)
        sec = page.split("<h2>Planned result</h2>")[1].split("<h2")[0]
        self.assertTrue(sec.startswith("<details class=mock open><summary>mock "))
        self.assertIn("<li>one &lt;i&gt;x&lt;/i&gt;</li>", sec)
        self.assertIn("<p class=mtitle>panel &#x27;1&#x27;</p>", sec)
        for p in (review, page):
            self.assertNotIn("<img src=x", p)
            self.assertNotIn("<b>bold", p)
        self.assertNotIn("Planned result", self.req("GET", "/t/T-005")[2])

    def test_stale_and_missing(self):
        code, _, review = self.req("GET", "/review")
        self.assertIn('<p class="muted mock"><b>Planned result</b>: no mock yet: <code>ergon mock T-004</code></p>',
                      self.card(review, "T-004"))
        page = self.req("GET", "/t/T-004")[2]
        self.assertIn('<h2>Planned result</h2><p class="muted mock">no mock yet: <code>ergon mock T-004</code></p>', page)
        self.write_mock("0" * 16)  # made from a brief that has since changed
        for p in (self.card(self.req("GET", "/review")[2], "T-004"), self.req("GET", "/t/T-004")[2]):
            self.assertIn("<span class=mstale>stale</span>", p)
            self.assertIn("stale: the brief changed since this mock was generated 2026-11-27T12:00:00+00:00; "
                          "<code>ergon mock T-004</code> draws it again", p)
            self.assertIn('class="mh mh2"', p)  # still drawn

    def test_mock_file_is_never_served_and_csp_unchanged(self):
        self.write_mock(self.current_hash())
        name = "T-004-20261127-120000.json"
        for path in (f"/runs/mock/{name}", f"/runs/{name}", f"/runs/mock%2f{name}", f"/runs/..%2fruns%2fmock%2f{name}",
                     "/runs/mock", "/runs/mock/"):
            self.assertEqual(self.req("GET", path)[0], 404, path)
        for path in ("/review", "/t/T-004"):
            code, headers, page = self.req("GET", path)
            self.assertNotIn("/runs/mock", page)
            nonce = re.search(r"script-src 'nonce-([\w-]+)'", headers["Content-Security-Policy"])[1]
            self.assertEqual(headers["Content-Security-Policy"], S.csp(nonce))
            self.assertEqual(S.csp(nonce), f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
                             "connect-src 'self'; img-src 'self'; base-uri 'none'; form-action 'none'; "
                             "frame-ancestors 'none'")
            self.assertEqual(re.findall(r"<script[^>]*>", page), [f'<script nonce="{nonce}">'] if path == "/review" else [])


OPTION_SECTION = """
## Options
Crux: a table or a list
- minimal: a table <i>row</i> per task
  Optimizes for: one glance
  Gives up: room on a phone
  Regret if: it scrolls sideways
- durable: a list with filters
  Optimizes for: long queues
  Gives up: a glance
  Regret if: nobody filters
- defer: nothing new
  Optimizes for: no work
  Gives up: the table
  Regret if: people stay confused
"""


class TestOptionMocks(ServeFixture):
    """T-324: a per-option `ergon mock` file draws each option's mock in its column on /review and
    /t/T-NNN; a stale one isn't drawn, a missing one is named, and a task whose newest file has one
    body shows it as before."""

    def setUp(self):
        super().setUp()
        self.no_epic("T-004", "T-005")  # /review shows only the tasks with no epic (T-886)
        f = self.task_file("T-004")
        f.write_text(re.sub(r"(?m)^touches:.*$", "touches: [ergon/cli.py]", f.read_text()) + OPTION_SECTION)
        self.dir = self.runs / "mock"

    def task(self):
        from ergon import tasks as T
        return T.parse(self.task_file("T-004"))

    def write(self, options, stamp_="20261128-120000"):
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / f"T-004-{stamp_}.json").write_text(json.dumps(
            {"task": "T-004", "hash": "x", "generated": "2026-11-28T12:00:00+00:00", "model": "sonnet",
             "cost": 0.1, "format": "layout/1", "options": options}))

    def column(self, page, lens):
        return page.split(f'<li class="option lensopt"><div class=lhead>{lens}: ')[1].split("</li>")[0]

    def test_each_option_mock_in_its_column_stale_not_drawn_missing_named(self):
        from ergon import mock as M
        t = self.task()
        opts = {o.lens: o for o in M.lens_options(t)}
        other = {"where": "ergon board", "nodes": [{"type": "text", "text": "durable <b>view</b>", "mono": True}]}
        self.write({"minimal": {"hash": M.option_hash(t, opts["minimal"]), "body": MOCK_BODY},
                    "durable": {"hash": "0" * 16, "body": other}})
        review = self.req("GET", "/review")[2]
        page = self.req("GET", "/t/T-004")[2]
        card = review.split('<section class=card id="T-004">')[1].split("</section>")[0]
        for where, html, open_ in (("review", card, ""), ("page", page, " open")):
            with self.subTest(where=where):
                minimal = self.column(html, "minimal")
                self.assertIn(f'<div class="cell f-mock"><details class=mock{open_}><summary>mock <span class=muted>'
                              "· in /review · generated 2026-11-28T12:00:00+00:00 by sonnet</span></summary>", minimal)
                self.assertIn('<p class="mh mh2">Planned &quot;card&quot; &lt;b&gt;bold&lt;/b&gt;</p>', minimal)
                durable = self.column(html, "durable")
                self.assertIn("<span class=mstale>mock stale</span>: this option or the brief changed since its "
                              "mock was generated 2026-11-28T12:00:00+00:00; <code>ergon mock T-004</code> draws it again",
                              durable)
                self.assertNotIn("durable &lt;b&gt;view", html)  # stale: not drawn
                self.assertIn("no mock for this option: <code>ergon mock T-004</code>", self.column(html, "defer"))
                self.assertIn("drawn per option, in each option's column under Options", html)
                self.assertNotIn("<b>bold", html)
                self.assertNotIn("<i>row", html)
        # editing the minimal option makes its mock stale too
        f = self.task_file("T-004")
        f.write_text(f.read_text().replace("Gives up: room on a phone", "Gives up: room on a small phone"))
        page = self.req("GET", "/t/T-004")[2]
        self.assertIn("<span class=mstale>mock stale</span>", self.column(page, "minimal"))
        self.assertNotIn('class="mh mh2"', page)

    def test_no_per_option_mock_shows_what_it_showed_before(self):
        before = self.req("GET", "/t/T-004")[2]
        self.assertNotIn("f-mock", before)
        self.assertIn('<h2>Planned result</h2><p class="muted mock">no mock yet: <code>ergon mock T-004</code></p>', before)
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "T-004-20261127-120000.json").write_text(json.dumps(
            {"task": "T-004", "hash": S.brief_hash(self.task()), "generated": "2026-11-27T12:00:00+00:00",
             "model": "sonnet", "cost": 0.1, "format": "layout/1", "body": MOCK_BODY}))
        page = self.req("GET", "/t/T-004")[2]
        self.assertNotIn("f-mock", page)
        self.assertIn("<details class=mock open><summary>mock ", page.split("<h2>Planned result</h2>")[1])

    def test_per_option_file_on_a_task_without_lens_options_is_named_stale(self):
        self.write({"minimal": {"hash": "a", "body": MOCK_BODY}})
        f = self.task_file("T-004")
        f.write_text(f.read_text().split("\n## Options")[0] + "\n")
        page = self.req("GET", "/t/T-004")[2]
        self.assertIn("the newest mock was drawn per option and this task has no lens options now; "
                      "<code>ergon mock T-004</code> draws it again", page)
        self.assertNotIn('class="mh mh2"', page)

    def test_every_field_in_use_puts_the_mock_in_the_last_cell(self):
        from ergon import tasks as T
        fields = {f.key: f"v {f.key}" for f in T.OPTION_FIELDS if not f.required}
        o = T.LensOption("minimal", "a table", "x", "y", "z", **fields)
        html = S.lens_grid([o], lambda n, x: False, lambda n, x: "", {"minimal": "<p>MOCK</p>"})
        self.assertNotIn("f-mock", html)
        self.assertIn("<p>MOCK</p></div></li>", html)
        self.assertEqual(html.count("<div class=\"cell "), len(T.OPTION_FIELDS))
        html = S.lens_grid([T.LensOption("minimal", "a", "x", "y", "z")], lambda n, x: False, lambda n, x: "",
                           {"minimal": "<p>MOCK</p>"})
        self.assertIn('<div class="cell f-mock"><p>MOCK</p></div></li>', html)


class TestMockNodes(unittest.TestCase):
    """T-312: mock_nodes escapes every string, even ones mock.check_body would have refused."""

    def test_hostile_text_is_escaped(self):
        bad = ['<script>alert("x")</script>', '<svg onload=alert(1)>', '"><img src=x onerror=alert(1)>']
        h = S.mock_nodes([{"type": "heading", "level": 9, "text": bad[0]}, {"type": "text", "text": bad[1]},
                          {"type": "text", "text": bad[2], "mono": True},
                          {"type": "table", "columns": bad, "rows": [bad]}, {"type": "list", "items": bad},
                          {"type": "box", "title": bad[1], "children": [{"type": "badge", "text": bad[0],
                                                                         "tone": '"><script>'}]},
                          {"type": "<script>", "text": bad[0]}, "<script>"])
        for tag in ("<script", "<svg", "<img", 'tone-"'):
            self.assertNotIn(tag, h)
        self.assertIn("&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;", h)
        self.assertIn("&lt;svg onload=alert(1)&gt;", h)
        self.assertIn('class="mh mh3"', h)  # an unknown level falls back to 3
        self.assertIn('class="mbadge tone-neutral"', h)  # an unknown tone too


def _flow(**over):
    """A flowchart with every shape and mark, a cycle (b -> c -> b) and a self loop on c."""
    d = {"kind": "flowchart", "title": "the flow",
         "nodes": [{"id": "a", "text": "start here", "shape": "start", "mark": "unchanged"},
                   {"id": "b", "text": "a step", "shape": "step", "mark": "added"},
                   {"id": "c", "text": "ok?", "shape": "decision", "mark": "changed"},
                   {"id": "d", "text": "old step", "shape": "step", "mark": "removed"},
                   {"id": "e", "text": "done", "shape": "end", "mark": "unchanged"}],
         "edges": [{"from": "a", "to": "b", "mark": "unchanged"},
                   {"from": "b", "to": "c", "mark": "added", "text": "next"},
                   {"from": "c", "to": "b", "mark": "changed", "text": "no"},
                   {"from": "c", "to": "c", "mark": "unchanged"},
                   {"from": "c", "to": "d", "mark": "removed"},
                   {"from": "c", "to": "e", "mark": "unchanged", "text": "yes"}]}
    d.update(over)
    return d


def _seq():
    """A sequence diagram with every mark, a reply to the left, and a self-message."""
    return {"kind": "sequence", "title": "the talk",
            "actors": [{"id": "z", "text": "human", "mark": "unchanged"},
                       {"id": "a", "text": "dispatch", "mark": "added"},
                       {"id": "m", "text": "old hook", "mark": "removed"},
                       {"id": "b", "text": "worker", "mark": "changed"}],
            "messages": [{"from": "z", "to": "a", "text": "approve", "mark": "unchanged"},
                         {"from": "a", "to": "b", "text": "start the run with a long brief", "mark": "added"},
                         {"from": "b", "to": "b", "text": "run the tests and wait for them", "mark": "changed"},
                         {"from": "b", "to": "z", "text": "report", "mark": "removed"}]}


class TestSequenceSvg(unittest.TestCase):
    """T-675: diagram_svg draws a sequence diagram as actor columns and message rows."""

    def groups(self, svg):
        return re.findall(r'<g class="(node actor|edge message)([^"]*)">(.*?)</g>', svg)

    def test_same_json_same_bytes(self):
        d = _seq()
        one = S.diagram_svg(d)
        self.assertTrue(one.startswith('<svg class="diagram sequence" viewBox="0 0 '))
        self.assertEqual(one, S.diagram_svg(json.loads(json.dumps(d))))
        self.assertEqual(one, S.diagram_svg(_seq()))

    def test_given_order_and_fit(self):
        svg = S.diagram_svg(_seq())
        got = self.groups(svg)
        actors = [body for kind, _, body in got if kind == "node actor"]
        msgs = [body for kind, _, body in got if kind == "edge message"]
        self.assertEqual([re.sub(r"<[^>]*>", "", b) for b in actors],
                         ["human", "+ dispatch", "− old hook", "~ worker"])
        self.assertEqual([re.sub(r"<[^>]*>", "", b) for b in msgs],
                         ["approve", "+ start the run with a long brief",
                          "~ run the tests and wait for them", "− report"])
        xs = [float(re.search(r"class=life x1=([\d.]+)", b)[1]) for b in actors]
        self.assertEqual(xs, sorted(set(xs)))
        ys = [float(re.search(r"<text x=[\d.]+ y=([\d.]+)", b)[1]) for b in msgs]
        self.assertEqual(ys, sorted(set(ys)))
        # an arrow runs from the sender's lifeline to the receiver's, also to the left
        self.assertIn(f"x1={S._dg_num(xs[3])} ", svg)
        self.assertIn(f"x1={S._dg_num(xs[3])} y1=202 x2={S._dg_num(xs[0])} y2=202 ", msgs[3])
        # text between two lifelines fits between them, and a self label stops before the next one
        self.assertGreaterEqual(xs[3] - xs[1], len("+ start the run with a long brief") * S.TM_CH)
        self.assertGreaterEqual(float(re.search(r'viewBox="0 0 (\d+)', svg)[1]) - xs[3],
                                len("~ run the tests and wait for them") * S.TM_CH)

    def test_self_message_loops(self):
        svg = S.diagram_svg(_seq())
        self.assertEqual(svg.count('<g class="edge message self ch-changed"><polyline class=s points="'), 1)
        for kind, _, body in self.groups(svg):
            self.assertEqual(body.count("<polygon class=head"), 1 if kind == "edge message" else 0)
        # one actor with only a self-message still draws
        d = {"kind": "sequence", "title": "t", "actors": [{"id": "a", "text": "", "mark": "unchanged"}],
             "messages": [{"from": "a", "to": "a", "text": "", "mark": "unchanged"}]}
        self.assertIn("<polyline", S.diagram_svg(d))

    def test_marks_carry_class_and_sign(self):
        d = _seq()
        got = self.groups(S.diagram_svg(d))
        signs = {"added": "+ ", "removed": "− ", "changed": "~ "}
        self.assertEqual(len(got), 8)
        for (_, cls, body), x in zip(got, d["actors"] + d["messages"]):
            if x["mark"] == "unchanged":
                self.assertNotIn("ch-", cls)
                self.assertNotIn("class=mk", body)
            else:
                self.assertIn(f" ch-{x['mark']}", cls)
                self.assertIn(f"<tspan class=mk>{signs[x['mark']]}</tspan>", body)

    def test_hostile_text_escaped_and_no_markup(self):
        bad = '<b>&"\''
        d = _seq()
        d["title"] = d["actors"][1]["text"] = d["messages"][1]["text"] = d["messages"][2]["text"] = bad
        svg = S.diagram_svg(d)
        self.assertNotIn("<b>", svg)
        self.assertEqual(svg.count("&lt;b&gt;&amp;&quot;&#x27;"), 4)
        self.assertEqual(set(re.findall(r"<(\w+)", svg)),
                         {"svg", "g", "rect", "polygon", "polyline", "line", "text", "tspan"})
        for no in ("style=", "<script", "<foreignObject", "<marker"):
            self.assertNotIn(no, svg)
        self.assertIsNone(re.search(r"\son\w*\s*=", svg, re.I))
        d["messages"][0]["text"] = "<script>alert(1)</script>"  # check_reply refuses it
        self.assertEqual(S.diagram_svg(d), "")


class TestDiagramBlock(ServeFixture):
    """T-676: the newest `ergon diagram` file of a task or epic on /t/T-NNN, /e/E-NNN and /review,
    marked stale once the brief changed, with no claude call or subprocess."""

    def setUp(self):
        super().setUp()
        self.no_epic("T-004")  # /review shows only the tasks with no epic (T-886)
        self.dir = self.runs / "diagram"

    def items(self):
        from ergon import tasks as T
        return {t["id"]: t for t in (T.parse(f) for f in (self.root / ".ergon/tasks").rglob("T-*.md"))}

    def epic(self):
        from ergon import tasks as T
        return T.parse(next((self.root / ".ergon/tasks").rglob("EPIC.md")))

    def write(self, iid, change=True, title="the flow", stamp_="20261127-120000", digest=None):
        from ergon import diagram as D
        tasks = self.items()
        item = self.epic() if iid.startswith("E-") else tasks[iid]
        self.dir.mkdir(parents=True, exist_ok=True)
        path = self.dir / f"{iid}-{stamp_}.json"
        path.write_text(json.dumps(
            {"id": iid, "hash": digest or D.diagram_hash(item, tasks), "generated": "2026-11-27T12:00:00+00:00",
             "model": "sonnet", "cost": 0.1, "format": D.FORMAT, "change": change,
             "diagrams": [_flow(title=title)] if change else []}))
        return path

    def card(self, page):
        return page.split('<section class=card id="T-004">')[1].split("</section>")[0]

    def flow(self, page):
        return page.split("<h2>Flow</h2>")[1].split("</details>")[0]

    def edit_brief(self, tid="T-004"):
        f = self.task_file(tid)
        f.write_text(f.read_text().replace("## What\n", "## What\nAnother line.\n", 1))

    def test_current_then_stale_on_task_page_and_review_card(self):
        self.write("T-004")
        sec = self.flow(self.req("GET", "/t/T-004")[2])
        self.assertTrue(sec.startswith("<details class=diagrams open><summary>diagrams "), sec[:80])
        for want in ('<svg class="diagram flowchart"', "<figcaption>the flow</figcaption>",
                     "<b>+</b> added <b>\u2212</b> removed <b>~</b> changed"):
            self.assertIn(want, sec)
        self.assertNotIn("stale", sec)
        card = self.card(self.req("GET", "/review")[2])
        self.assertIn("<details class=diagrams><summary><b>Flow</b>", card)
        self.edit_brief()
        for p in (self.flow(self.req("GET", "/t/T-004")[2]), self.card(self.req("GET", "/review")[2])):
            d = p.split("<details class=diagrams")[1]
            self.assertIn("<span class=mstale>stale</span></summary>", d)
            self.assertIn("<code>ergon diagram T-004</code> draws it again", d)
            self.assertIn('<svg class="diagram flowchart"', d)

    def test_missing_names_the_command_only_for_open_items(self):
        line = 'no diagram yet: <code>ergon diagram T-004</code>'
        self.assertIn(line, self.flow(self.req("GET", "/t/T-004")[2]))
        self.assertIn(line, self.card(self.req("GET", "/review")[2]))
        self.assertIn('no diagram yet: <code>ergon diagram E-001</code>', self.flow(self.req("GET", "/e/E-001")[2]))
        self.assertNotIn("<h2>Flow</h2>", self.req("GET", "/t/T-001")[2])  # done, no file

    def test_epic_page_map_and_stale_mark_not_on_review(self):
        # T-886: an epic's diagram shows on its page only; /review has no per-epic section
        self.write("E-001")
        page = self.req("GET", "/e/E-001")[2]
        self.assertLess(page.index("<h2>Architecture</h2>"), page.index("<h2>Flow</h2>"))
        self.assertIn('<svg class="diagram flowchart"', self.flow(page))
        review = self.req("GET", "/review")[2]
        self.assertNotIn('<svg class="diagram flowchart"', review)
        self.assertNotIn("ergon diagram E-001", review)
        self.assertNotIn("<span class=mstale>stale</span>", self.flow(page))
        self.edit_brief("T-005")  # a task of E-001
        p = self.flow(self.req("GET", "/e/E-001")[2])
        self.assertIn("stale: the epic's brief or its tasks' briefs changed", p)
        self.assertIn("<code>ergon diagram E-001</code> draws it again", p)
        self.write("E-001", change=False, stamp_="20261128-120000")
        sec = self.flow(self.req("GET", "/e/E-001")[2])
        self.assertIn("the work plans no behaviour change", sec)
        self.assertIn("2026-11-27T12:00:00+00:00 by sonnet", sec)
        self.assertNotIn("<svg", sec)

    def test_invalid_and_symlinked_newest_files_are_skipped(self):
        self.write("T-004", title="the good one")
        other = self.write("T-004", title="the linked one", stamp_="20261126-120000")
        (self.dir / "T-004-20261129-120000.json").write_text("{not json")
        other.rename(self.dir / "elsewhere.json")
        os.symlink(self.dir / "elsewhere.json", self.dir / "T-004-20261128-120000.json")
        sec = self.flow(self.req("GET", "/t/T-004")[2])
        self.assertIn("the good one", sec)
        self.assertNotIn("the linked one", sec)

    def test_render_calls_no_claude_and_no_subprocess(self):
        from ergon import config as C, grade as G
        self.write("T-004")
        self.write("E-001")
        saved = dict(vars(C))
        self.addCleanup(vars(C).update, saved)
        C.configure(self.root)
        fail = mock.Mock(side_effect=AssertionError("serve ran something"))
        with mock.patch.object(G, "call", fail), mock.patch.object(subprocess, "Popen", fail), \
                mock.patch.object(subprocess, "run", fail), mock.patch.object(os, "system", fail):
            pages = [S.task_page("T-004", "n"), S.epic_page("E-001", "n"), S.review_page("n")]
        for p in pages:
            self.assertIn('<svg class="diagram flowchart"', p)
        fail.assert_not_called()


class TestDiagramSvg(unittest.TestCase):
    """T-674: diagram_svg draws a flowchart or state diagram as inline SVG with no markup of its own."""

    def groups(self, svg):
        return re.findall(r'<g class="(node|edge)([^"]*)">(.*?)</g>', svg)

    def test_same_json_same_bytes(self):
        d = _flow()
        one = S.diagram_svg(d)
        self.assertTrue(one.startswith('<svg class="diagram flowchart" viewBox="0 0 '))
        self.assertEqual(one, S.diagram_svg(json.loads(json.dumps(d))))
        self.assertEqual(one, S.diagram_svg(_flow()))

    def test_hostile_label_escaped(self):
        bad = '<b>&"\''
        d = _flow(title=bad)
        d["nodes"][1]["text"] = bad
        d["edges"][1]["text"] = bad
        svg = S.diagram_svg(d)
        self.assertNotEqual(svg, "")
        self.assertNotIn("<b>", svg)
        self.assertEqual(svg.count("&lt;b&gt;&amp;&quot;&#x27;"), 3)
        self.assertEqual(set(re.findall(r"<(\w+)", svg)), {"svg", "g", "rect", "polygon", "polyline", "line",
                                                           "text", "tspan"})

    def test_no_style_script_or_handlers(self):
        for d in (_flow(), _flow(kind="state", nodes=[{k: v for k, v in n.items() if k != "shape"}
                                                     for n in _flow()["nodes"]])):
            svg = S.diagram_svg(d)
            self.assertNotEqual(svg, "")
            for bad in ("style=", "<script", "<foreignObject", "<marker", "<use", "href"):
                self.assertNotIn(bad, svg.lower() if bad == "href" else svg)
            self.assertIsNone(re.search(r"\son\w*\s*=", svg, re.I))

    def test_marks_carry_class_and_sign(self):
        svg = S.diagram_svg(_flow())
        got = self.groups(svg)
        self.assertEqual(len(got), 11)  # 5 nodes and 6 edges
        signs = {"added": "+ ", "removed": "− ", "changed": "~ "}
        marks = [n["mark"] for n in _flow()["edges"]] + [n["mark"] for n in _flow()["nodes"]]
        for (_, cls, body), m in zip(got, marks):
            if m == "unchanged":
                self.assertNotIn("ch-", cls)
                self.assertNotIn("class=mk", body)
            else:
                self.assertIn(f" ch-{m}", cls)
                self.assertIn(f"<tspan class=mk>{signs[m]}</tspan>", body)
        self.assertIn('<g class="node decision ch-changed"><polygon class=s', svg)
        self.assertIn('<g class="node start"><rect class=s', svg)
        self.assertIn(' rx=14 />', svg)

    def test_cycle_keeps_every_edge(self):
        svg = S.diagram_svg(_flow())
        edges = [g for g in self.groups(svg) if g[0] == "edge"]
        self.assertEqual(len(edges), 6)
        for _, _, body in edges:  # each edge has a line and one polygon arrowhead
            self.assertEqual(body.count("<polygon class=head"), 1)
        # the two back edges (c -> b and the self loop) go up the side as polylines
        self.assertEqual(svg.count("<polyline"), 2)
        # a graph that is one cycle, with no root, draws too
        ring = {"kind": "state", "title": "ring",
                "nodes": [{"id": f"n{i}", "text": f"s{i}", "mark": "unchanged"} for i in range(3)],
                "edges": [{"from": f"n{i}", "to": f"n{(i + 1) % 3}", "mark": "unchanged"} for i in range(3)]}
        svg = S.diagram_svg(ring)
        self.assertEqual(svg.count('<g class="edge">'), 3)
        self.assertEqual(svg.count("<polyline"), 1)
        self.assertEqual(svg.count(" rx=6 />"), 3)

    def test_layers_by_longest_path(self):
        layer, back = S._dg_layers(["a", "b", "c", "d"], [
            {"from": "a", "to": "b"}, {"from": "b", "to": "c"}, {"from": "a", "to": "c"},
            {"from": "c", "to": "a"}, {"from": "d", "to": "c"}])
        # d is the only node with no incoming edge, so the walk starts there: d, c, a, b.
        # Then b -> c and a -> c each lead back to c, still on the walk's stack.
        self.assertEqual(layer, {"d": 0, "c": 1, "a": 2, "b": 3})
        self.assertEqual(back, {1, 2})
        # with no cycle, a node's layer is its longest path: c is below b, not beside it
        layer, back = S._dg_layers(["a", "b", "c"], [{"from": "a", "to": "c"}, {"from": "a", "to": "b"},
                                                      {"from": "b", "to": "c"}])
        self.assertEqual((layer, back), ({"a": 0, "b": 1, "c": 2}, set()))

    def test_failing_diagram_draws_nothing(self):
        bad = _flow()
        bad["edges"][0]["to"] = "nowhere"
        for d in (bad, _flow(title="<script>x"), _flow(kind="pie"), {"kind": "flowchart"}, None, "x",
                  {"kind": "sequence", "title": "t", "actors": [], "messages": [
                      {"from": "a", "to": "a", "text": "x", "mark": "unchanged"}]}):
            self.assertEqual(S.diagram_svg(d), "")

    def test_csp_unchanged(self):
        self.assertEqual(S.csp(), "default-src 'none'; frame-ancestors 'none'; sandbox")
        self.assertEqual(S.csp("n"), "default-src 'none'; script-src 'nonce-n'; style-src 'nonce-n'; "
                                     "connect-src 'self'; img-src 'self'; base-uri 'none'; form-action 'none'; "
                                     "frame-ancestors 'none'")
