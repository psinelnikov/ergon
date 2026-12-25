"""Tests for `ergon report` (split from test_ergon.py, T-436); shared fixtures live in test_ergon.py.

Run: python3 tests/run_parallel.py (in parallel), or python3 -m unittest discover -s tests
"""
import json
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_concepts import set_field  # noqa: E402
from test_ergon import Project, end, history, sh, stamp  # noqa: E402


class TestStats(Project):
    def test_stats_per_tier(self):
        self.ergon("new", "task", "A", "--tier", "sonnet")
        self.ergon("new", "task", "B", "--tier", "haiku")
        runs = self.root / ".ergon/tasks" / "runs"
        runs.mkdir(parents=True, exist_ok=True)

        def log(name, result, cost, **kw):
            (runs / name).write_text(json.dumps({"result": result, "total_cost_usd": cost, **kw}))
        log("T-001-20261101-100000.json", "RESULT: done", 1.0)
        log("T-001-20261102-100000.json", "RESULT: blocked — x", 0.5)
        log("T-001-20261103-100000.json", "RESULT: blocked — y", 0.5)
        log("T-002-20261103-100000.json", "RESULT: done", 0.25)
        log("T-002-20261001-100000.json", "RESULT: done", 9)  # before --since
        (runs / "T-002-20261104-100000.json").write_text("")  # timed out
        (runs / "T-002-20261104-100000.err").write_text("timed out after 60 min\n")
        (runs / "T-001-20261105-100000.json").write_text("not json")
        (runs / "junk.json").write_text(json.dumps({"result": "RESULT: done"}))  # misnamed log: skipped
        (runs / "dispatch.json").write_text(json.dumps({"pid": 1, "beat": "x"}))  # not a log: ignored
        (runs / "notes.json").write_text("not json")  # neither a log's name nor its shape: ignored
        out = self.ergon("stats", "--since", "2026-11-01").stdout
        rows = {l.split()[0]: l.split() for l in out.splitlines() if l.split()[:1] in (["medium"], ["easy"])}
        self.assertEqual(rows["medium"], ["medium", "3", "1", "2", "67%", "0", "0"])
        self.assertEqual(rows["easy"], ["easy", "2", "1", "1", "50%", "1", "0"])
        self.assertIn("T-001 x2", out)
        self.assertIn("skipped 2", out)
        self.assertNotIn("share of the limits", out)  # no history row: nothing to show

    def test_stats_and_report_share_per_tier_provider_and_model(self):
        """T-821: `ergon stats` and `ergon report` show the share of both limits per tier, with one
        line per provider and model: measured calls, an older Claude run estimated from its cost
        (≈), and an older Codex run that is not measured. No dollar amount."""
        self.ergon("new", "task", "A", "--tier", "sonnet")
        self.ergon("new", "task", "B", "--tier", "haiku")
        runs = self.root / ".ergon/tasks" / "runs"
        (runs / "T-001-20261101-100000.json").write_text(json.dumps({"result": "RESULT: done", "total_cost_usd": 1}))
        (runs / "T-002-20261101-100000.json").write_text(json.dumps({"result": "RESULT: done"}))

        def call(task, kind, points, model, provider, started):
            base = {"at": "2026-11-01T10:00:00+00:00", "task": task, "epic": None, "event": "window_call",
                    "call": f"{task}-{started}", "provider": provider, "kind": kind, "model": model, "started": started}
            return [dict(base, pid=1, deadline=started + 600, points={}),
                    dict(base, ended=started + 60, points=points, unmeasured=[])]
        end = lambda task, **kw: {"at": "2026-11-01T10:00:00+00:00", "task": task, "epic": None,
                                  "event": "worker_end", "verdict": "done", **kw}
        rows = [{"at": "2026-10-01T10:00:00+00:00", "task": None, "epic": None, "event": "window", "same": True,
                 "before": 0.0, "after": 0.08, "week_same": True, "week_before": 0.0, "week_after": 0.04, "cost": 1.0},
                end("T-001", cost=0.5),  # older Claude: 8 and 4 points per dollar
                end("T-002", cli="codex"),  # older Codex: no cost
                *call("T-001", "worker", {"5h": 4, "7d": 1}, "claude-opus-5-5", "claude", 1000), end("T-001", cost=0.3),
                *call("T-001", "fix", {"5h": 2, "7d": 1}, "claude-sonnet-5-5", "claude", 2000), end("T-001", cost=0.2),
                *call("T-002", "review", {"5h": 6, "7d": 2}, "gpt-6.1-terra", "codex", 3000),
                {"at": "2026-11-01T10:00:00+00:00", "task": "T-002", "epic": None, "event": "review", "verdict": "pass",
                 "cli": "codex"}]
        with open(runs / "history.jsonl", "a") as f:
            f.write("".join(json.dumps(r) + "\n" for r in rows))
        out = self.ergon("stats").stdout
        self.assertIn("\n  easy    5h 6%, 7d 2%  (per run 5h 6%, 7d 2%)\n"
                      "    codex 5h 6%, 7d 2%\n"
                      "      gpt-6.1-terra 5h 6%, 7d 2%\n"
                      "      unknown not measured\n"
                      "  medium  5h ≈10%, 7d ≈4%  (per run 5h ≈10%, 7d ≈4%)\n"
                      "    claude 5h ≈10%, 7d ≈4%\n"
                      "      claude-opus-5-5 5h 4%, 7d 1%\n"
                      "      claude-sonnet-5-5 5h 2%, 7d 1%\n"
                      "      unknown 5h ≈4%, 7d ≈2%\n", out)
        self.assertNotRegex(out, r"\$\d")
        report = self.ergon("report").stdout
        # a total over both providers keeps one pair each
        self.assertIn("Usage\n  claude 5h ≈10%, 7d ≈4%; codex 5h 6%, 7d 2% over 2 run(s)\n"
                      "    medium  5h ≈10%, 7d ≈4%  1 run(s)\n"
                      "      claude 5h ≈10%, 7d ≈4%\n"
                      "        claude-opus-5-5 5h 4%, 7d 1%\n", report)
        self.assertIn("    easy    5h 6%, 7d 2%  1 run(s)\n      codex 5h 6%, 7d 2%\n", report)
        self.assertNotRegex(report, r"\$\d")


    def test_stats_main_checkout_sessions(self):  # T-407
        cfg, home = self.root / "cfg", self.root / "home"
        home.mkdir()
        self.env.update(CLAUDE_CONFIG_DIR=str(cfg), HOME=str(home))
        name = re.sub(r"[^A-Za-z0-9]", "-", str(home))
        line = lambda mid, ts, out: json.dumps({"type": "assistant", "timestamp": ts, "message": {
            "id": mid, "model": "m", "usage": {"input_tokens": 1, "output_tokens": out, "cache_read_input_tokens": 500}}}, separators=(",", ":"))
        for folder, sid, ts, out in ((name, "a", "2026-11-20T10:00:00Z", 100), (name, "b", "2026-10-01T10:00:00Z", 50),
                                     (name + "--claude-worktrees-T-1", "w", "2026-11-20T10:00:00Z", 999)):
            (cfg / "projects" / folder).mkdir(parents=True, exist_ok=True)
            (cfg / "projects" / folder / f"{sid}.jsonl").write_text(line("m" + sid, ts, out) + "\n")
        pick = lambda *a: [l for l in self.ergon("stats", *a).stdout.splitlines() if l.startswith("main checkout sessions:")]
        self.assertEqual(pick(), ["main checkout sessions: 2, not measured, cache-read 1K, output 150 (not counted in budget_cap)"])
        self.assertEqual(pick("--since", "2026-11-01"),
                         ["main checkout sessions: 1, not measured, cache-read 500, output 100 (not counted in budget_cap)"])

    def test_stats_mean_cache_read_per_tier(self):  # T-406
        self.ergon("new", "task", "A", "--tier", "opus")
        runs = self.root / ".ergon/tasks" / "runs"
        runs.mkdir(parents=True, exist_ok=True)
        use = lambda n: {"usage": {"cache_read_input_tokens": n}}
        for name, extra in (("20261101", use(1_000_000)), ("20261110", use(2_500_000)), ("20261120", {})):
            (runs / f"T-001-{name}-100000.json").write_text(json.dumps(
                {"result": "RESULT: done", "total_cost_usd": 1, **extra}))
        row = lambda *a: [l.split() for l in self.ergon("stats", *a).stdout.splitlines() if l.startswith("hard")][0]
        # a log without usage counts as 0 and is a run, not skipped: (1.0M + 2.5M + 0) / 3
        self.assertEqual(row()[-1], "1.17M")
        self.assertNotIn("skipped", self.ergon("stats").stdout)
        self.assertEqual(row("--since", "2026-11-05")[-1], "1.25M")  # (2.5M + 0) / 2

    def test_stats_ignores_a_limit_stop(self):
        self.ergon("new", "task", "A", "--tier", "sonnet")
        runs = self.root / ".ergon/tasks" / "runs"
        runs.mkdir(parents=True, exist_ok=True)
        (runs / "T-001-20261101-100000.json").write_text(json.dumps({"result": "RESULT: done", "total_cost_usd": 1.0}))
        (runs / "T-001-20261102-100000.json").write_text(json.dumps(
            {"result": "You've hit your session limit", "is_error": True, "total_cost_usd": 0}))
        out = self.ergon("stats").stdout
        row = [l.split() for l in out.splitlines() if l.split()[:1] == ["medium"]][0]
        self.assertEqual(row[:5], ["medium", "1", "1", "0", "0%"])
        self.assertNotIn("T-001 x", out)

    def test_stats_ignores_an_outage_run(self):  # T-559
        self.ergon("new", "task", "A", "--tier", "sonnet")
        runs = self.root / ".ergon/tasks" / "runs"
        runs.mkdir(parents=True, exist_ok=True)
        (runs / "T-001-20261101-100000.json").write_text(json.dumps({"result": "RESULT: done", "total_cost_usd": 1.0}))
        (runs / "T-001-20261102-100000.json").write_text(json.dumps(
            {"result": "", "is_error": True, "api_error": "connection_failed", "total_cost_usd": 0}))
        out = self.ergon("stats").stdout
        row = [l.split() for l in out.splitlines() if l.split()[:1] == ["medium"]][0]
        self.assertEqual(row[:5], ["medium", "1", "1", "0", "0%"])
        self.assertNotIn("T-001 x", out)


class TestStatsByComponent(Project):
    config = 'concepts = ".ergon/concepts.toml"\n'
    MAP = """[[concern]]
id = "c"
label = "C"

[[component]]
id = "c.web"
concern = "c"
label = "Web"
files = ["web/*"]
terms = ["web"]

[[component]]
id = "c.db"
concern = "c"
label = "DB"
files = ["db/*"]
terms = ["db"]
"""

    def setUp(self):
        super().setUp()
        (self.root / ".ergon/concepts.toml").write_text(self.MAP)
        sh("git", "add", "-A", cwd=self.root)
        sh("git", "commit", "-qm", "map", cwd=self.root)

    def log(self, name, result, cost):
        runs = self.root / ".ergon/tasks" / "runs"
        runs.mkdir(parents=True, exist_ok=True)
        (runs / name).write_text(json.dumps({"result": result, "total_cost_usd": cost}))

    def rows(self, *args):
        out = self.ergon("stats", "--by", "component", *args).stdout
        return {l.split("  ")[0]: l[len(l.split("  ")[0]):].split()
                for l in out.splitlines() if l.startswith(("c.", "not in the map"))}, out

    def test_rows_per_component(self):
        self.ergon("new", "task", "Fix", "--tier", "sonnet", "--category", "bugfix")  # by tag and touches
        self.ergon("new", "task", "Add", "--tier", "haiku", "--category", "feature", "--touches", "web/a.py,db/a.py")
        self.ergon("new", "task", "Elsewhere", "--tier", "opus")
        set_field(self.task_file("T-001"), "concepts", "[c.web]")
        set_field(self.task_file("T-001"), "touches", "[web/b.py]")  # tag and touch: counted once
        stamp(self.task_file("T-001"), record=True)
        end(self.task_file("T-001"), "done")
        with open(self.root / ".ergon/tasks" / "runs" / "history.jsonl", "a") as f:
            for row in ({"event": "escalated", "task": "T-001", "from": "medium", "to": "hard"},
                        {"event": "approved", "task": "T-001", "tier": "hard"}):  # no second raise
                f.write(json.dumps({"at": "2026-11-02T10:00:00+00:00", **row}) + "\n")
        self.log("T-001-20261101-100000.json", "RESULT: blocked — x", 1.0)
        self.log("T-001-20261102-100000.json", "RESULT: done", 2.0)
        self.log("T-001-20261102-110000-fix1.json", "RESULT: done", 0.5)
        self.log("T-003-20261001-100000.json", "RESULT: done", 4.0)
        rows, out = self.rows()
        # tasks, bugfix%, runs, blocked%, fixes, tier, raises
        self.assertEqual(rows["c.web"], ["2", "50%", "2", "50%", "1", "medium", "1"])
        self.assertEqual(rows["c.db"], ["1", "0%", "0", "-", "0", "-", "0"])
        self.assertEqual(rows["not in the map"], ["1", "0%", "1", "0%", "0", "-", "0"])
        self.assertIn("A task counts under each of its components.", out)
        rows = self.rows("--since", "2026-11-03")[0]
        self.assertEqual(rows["c.web"], ["2", "50%", "0", "-", "0", "medium", "0"])
        # T-821: a task's runs count their share under each of its components
        with open(self.root / ".ergon/tasks" / "runs" / "history.jsonl", "a") as f:
            f.write(json.dumps({"at": "2026-11-02T10:00:00+00:00", "task": "T-001", "epic": None, "event": "window_call",
                                "call": "c", "provider": "claude", "kind": "worker", "model": "claude-opus-5-5",
                                "started": 1000, "ended": 1060, "points": {"5h": 3, "7d": 1}, "unmeasured": []}) + "\n")
        out = self.rows()[1]
        self.assertIn("share of the limits per component", out)
        self.assertIn("\n  c.web   5h 3%, 7d 1%  (per run 5h 2%, 7d <1%)\n    claude 5h 3%, 7d 1%\n", out)

    def work(self, subject, *files):
        for f in files:
            (self.root / f).parent.mkdir(exist_ok=True)
            with open(self.root / f, "a") as out:
                out.write(subject + "\n")
        sh("git", "add", "-A", cwd=self.root)
        sh("git", "commit", "-qm", subject, cwd=self.root)

    def test_co_change(self):
        (self.root / ".ergon/concepts.toml").write_text(
            self.MAP + '\n[[component]]\nid = "c.doc"\nconcern = "c"\nlabel = "Doc"\nfiles = ["doc/*"]\n'
            'terms = ["doc"]\n\n[[component]]\nid = "c.x"\nconcern = "c"\nlabel = "X"\n'
            'files = ["web/shared.py"]\nterms = ["x"]\n\n[[ignore]]\nid = "skip"\nlabel = "Skip"\nfiles = ["doc/skip.md"]\n')
        for n in range(1, 8):
            self.ergon("new", "task", f"T{n}", "--tier", "sonnet")
        for n in (1, 2):
            # an ignored file and a file in no component form no pair
            self.work(f"both (T-00{n})", "web/a.py", "db/a.py", "doc/skip.md", "other.txt")
        # web/shared.py is listed by c.web and c.x: it forms no pair, or c.x+c.db would reach 3
        self.work("shared (T-001)", "web/shared.py")
        self.work("shared (T-002)", "web/shared.py")
        self.work("shared (T-003)", "web/shared.py", "db/b.py")
        self.work("web half (T-003)", "web/a.py")  # a pair counts across a task's commits
        self.work("db half (T-003)", "db/a.py")
        for n in (4, 5):
            self.work(f"web doc (T-00{n})", "web/a.py", "doc/a.md")
        for n in (6, 7):
            self.work(f"db doc (T-00{n})", "db/a.py", "doc/a.md")
        out = self.ergon("stats", "--co-change").stdout
        rows = [l.split() for l in out.splitlines() if l.startswith("c.")]
        # pair, tasks with both, each component's own tasks, examples. web+doc and db+doc: seen twice
        self.assertEqual(rows, [["c.web", "c.db", "3", "5", "5", "T-001", "T-002", "T-003"]])
        r = self.ergon("stats", "--co-change", "--epic", "E-001", check=False)
        self.assertIn("doesn't go with", r.stderr)

    def test_epic_and_approver_flags(self):
        self.ergon("new", "epic", "Big")
        self.ergon("new", "task", "In", "--tier", "sonnet", "--epic", "E-001", "--touches", "web/a.py")
        self.ergon("new", "task", "Out", "--tier", "sonnet", "--touches", "web/a.py")
        self.assertEqual(self.rows("--epic", "E-001")[0]["c.web"][0], "1")
        r = self.ergon("stats", "--by", "component", "--approvers", check=False)
        self.assertIn("doesn't go with", r.stderr)


class TestTrustPyramid(Project):
    ROWS = [
        {"at": "2026-11-16T10:00:00+00:00", "event": "verify", "task": "T-001", "ok": False, "layer": "static"},
        {"at": "2026-11-16T10:01:00+00:00", "event": "verify", "task": "T-001", "ok": False},  # old row: runtime
        {"at": "2026-11-16T10:02:00+00:00", "event": "verify", "task": "T-001", "ok": True, "layer": "static"},
        {"at": "2026-11-17T10:00:00+00:00", "event": "review", "task": "T-001", "verdict": "fail"},
        {"at": "2026-11-17T10:01:00+00:00", "event": "review", "task": "T-001", "verdict": "pass"},
        {"at": "2026-11-24T10:00:00+00:00", "event": "rejected", "task": "T-002", "from": "review", "to": "ready"},
        {"at": "2026-11-24T10:01:00+00:00", "event": "rejected", "task": "T-003", "from": "proposed", "to": "dropped"},
        {"at": "2026-11-24T10:02:00+00:00", "event": "verify", "task": "T-002", "ok": False, "layer": "prove"},
        {"at": "2026-11-24T10:03:00+00:00", "event": "answered", "task": "T-002"},
        {"at": "2026-11-24T10:04:00+00:00", "event": "mystery", "task": "T-002"},
    ]

    def test_catches_per_layer_and_week(self):
        from ergon import history
        c = history.catches(self.ROWS)
        self.assertEqual(c["weeks"], {"2026-W47": {"static": 1, "runtime": 1, "review": 1},
                                      "2026-W48": {"human": 1, "prove": 1}})
        self.assertEqual(c["totals"], {"static": 1, "runtime": 1, "review": 1, "human": 1, "prove": 1})
        self.assertEqual(c["answers"], 1)
        self.assertAlmostEqual(c["late"], 0.4)
        self.assertEqual(history.catches(self.ROWS, since="2026-11-20")["totals"], {"human": 1, "prove": 1})
        self.assertIsNone(history.catches([])["late"])

    def test_stats_counts_breakdowns(self):
        self.ergon("new", "epic", "Big")
        runs = self.root / ".ergon/tasks" / "runs" / "breakdown"
        runs.mkdir(parents=True, exist_ok=True)
        (runs / "E-001-20261105-100000.json").write_text(json.dumps({"total_cost_usd": 1.5}))
        (runs / "E-002-20261105-100000.json").write_text(json.dumps({"total_cost_usd": 2}))
        (runs / "E-001-20261001-100000.json").write_text(json.dumps({"total_cost_usd": 9}))
        out = self.ergon("stats", "--since", "2026-11-01").stdout
        self.assertIn("epic breakdowns: 2 runs, not measured", out)  # logs only: no history row to read
        with open(self.root / ".ergon/tasks" / "runs" / "history.jsonl", "a") as f:
            f.write(json.dumps({"at": "2026-11-05T10:00:00+00:00", "task": None, "epic": "E-001", "event": "window_call",
                                "call": "b", "provider": "claude", "kind": "breakdown", "model": "claude-opus-5-5",
                                "started": 1000, "ended": 1060, "points": {"5h": 3, "7d": 1}, "unmeasured": []}) + "\n")
        out = self.ergon("stats", "--since", "2026-11-01", "--epic", "E-001").stdout
        self.assertIn("epic breakdowns: 1 run, 5h 3%, 7d 1%", out)

    def test_stats_counts_epic_resolvers(self):
        self.ergon("new", "epic", "Big")
        runs = self.root / ".ergon/tasks" / "runs" / "resolve"
        runs.mkdir(parents=True, exist_ok=True)
        (runs / "E-001-20261105-100000.json").write_text(json.dumps({"total_cost_usd": 1.25}))
        (runs / "E-002-20261105-100000.json").write_text(json.dumps({"total_cost_usd": 2}))
        out = self.ergon("stats", "--since", "2026-11-01").stdout
        self.assertIn("epic resolvers: 2 runs, not measured", out)
        out = self.ergon("stats", "--since", "2026-11-01", "--epic", "E-001").stdout
        self.assertIn("epic resolvers: 1 run, not measured", out)

    def test_stats_prints_section(self):
        runs = self.root / ".ergon/tasks" / "runs"
        runs.mkdir(parents=True, exist_ok=True)
        (runs / "history.jsonl").write_text("".join(json.dumps(r) + "\n" for r in self.ROWS))
        out = self.ergon("stats").stdout
        self.assertIn("trust pyramid", out)
        self.assertIn("2026-W48", out)
        self.assertIn("caught by review + human: 40%", out)


class TestApproverSignals(Project):
    def rows(self):
        def r(day, tid, event, **kw):
            return {"at": f"{day}T10:00:00+00:00", "task": tid, "epic": None, "event": event, **kw}
        ap = lambda tid, by, tier, **kw: r("2026-11-02", tid, "approved", by=by, tier=tier, **kw)
        return [
            ap("T-001", "Tester", "medium"), r("2026-11-03", "T-001", "landed"),
            ap("T-002", "Tester", "easy", approvers=["Tester", "Bob"]), r("2026-11-03", "T-002", "landed"),
            ap("T-003", "Tester", "easy"),
            r("2026-11-03", "T-003", "escalated", **{"from": "easy", "to": "medium"}),
            r("2026-11-04", "T-003", "landed"),
            ap("T-004", "Bob", "hard"), r("2026-11-03", "T-004", "review", verdict="fail"),
            r("2026-11-03", "T-004", "review", verdict="fail"), r("2026-11-04", "T-004", "review", verdict="pass"),
            r("2026-11-04", "T-004", "landed"),
            ap("T-005", "Tester", "medium"), r("2026-11-03", "T-005", "question"),
            r("2026-11-03", "T-005", "blocked", reason="x", asked=True),
            ap("T-006", "Tester", "medium"),
            r("2026-11-03", "T-006", "blocked", reason="outside: trunk red", asked=False),
            ap("T-007", "Bob", "hard"), r("2026-11-03", "T-007", "landed"),
            r("2026-11-04", "T-007", "rejected", **{"from": "review", "to": "ready"}),
            r("2026-10-01", "T-009", "approved", by="Bob", tier="human"),  # before --since
        ]

    def setUp(self):
        super().setUp()
        for n in range(1, 9):
            self.ergon("new", "task", f"Job {n}", "--tier", "haiku")
        stamp(self.task_file("T-008"))  # approved only through its stamp, no history row
        f = self.task_file("T-008")
        f.write_text(f.read_text().replace("Tester 2026-01-01", "Carol 2026-11-05 sha256:abcd1234"))
        runs = self.root / ".ergon/tasks" / "runs"
        runs.mkdir(parents=True, exist_ok=True)
        (runs / "history.jsonl").write_text("".join(json.dumps(r) + "\n" for r in self.rows()))

    def stats(self, *a):
        return self.ergon("stats", "--since", "2026-11-01", *a).stdout

    def line(self, out, name):
        return [l for l in out.splitlines() if l.startswith(name + " ")][0]

    def test_default_is_own_record(self):
        out = self.stats()
        self.assertIn("approver signals (not verdicts", out)
        row = self.line(out, "Tester").split()
        # approved landed esc% block% asked% fixes/landed sent-back% mix
        self.assertEqual(row[1:8], ["5", "3", "20%", "0%", "20%", "0.00", "0%"])
        self.assertEqual(" ".join(row[8:]), "e 2 / m 3")
        self.assertNotRegex(out, r"(?m)^(Bob|Carol) ")

    def test_other_approver(self):
        out = self.stats("--approver", "Bob")
        self.assertNotRegex(out, r"(?m)^Tester ")
        row = self.line(out, "Bob").split()
        self.assertEqual(row[1:8], ["3", "3", "0%", "0%", "0%", "0.67", "33%"])  # the outside: block isn't Bob's
        self.assertEqual(" ".join(row[8:]), "e 1 / h 2")

    def test_all_approvers_stamp_and_since(self):
        out = self.stats("--approvers")
        for name in ("Tester", "Bob", "Carol"):
            self.assertRegex(out, rf"(?m)^{name} ")
        self.assertEqual(self.line(out, "Carol").split()[1:3], ["1", "0"])  # from its stamp
        self.assertNotIn("hu 1", out)  # the October row is out of range
        self.assertRegex(out, r"2026-W45  landed 3  esc 33%")
        self.assertNotIn("(n<3)", out)

    def test_unknown_approver(self):
        f = self.task_file("T-007")
        f.write_text(f.read_text().replace("approved: ", "approved: ???? ", 1))
        with (self.root / ".ergon/tasks" / "runs" / "history.jsonl").open("a") as h:
            h.write(json.dumps({"at": "2026-11-03T10:00:00+00:00", "task": "T-010", "epic": None,
                                "event": "approved", "tier": "easy"}) + "\n")
        self.assertRegex(self.stats("--approvers"), r"(?m)^\(unknown\) +1 ")

    def test_auto_approved_counts_under_root_approver(self):
        def r(tid, **kw):
            return {"at": "2026-11-03T10:00:00+00:00", "task": tid, "epic": None, **kw}
        with (self.root / ".ergon/tasks" / "runs" / "history.jsonl").open("a") as h:
            for row in (r("T-020", event="approved", by="auto", tier="easy", root="T-004", parent="T-004", depth=1),
                        r("T-020", event="landed"),
                        r("T-021", event="approved", by="auto", tier="easy", root="T-999", parent="T-999", depth=1)):
                h.write(json.dumps(row) + "\n")
        out = self.stats("--approvers")
        self.assertEqual(self.line(out, "Bob").split()[1:3], ["4", "4"])  # T-002, T-004, T-007 and T-020
        self.assertEqual(self.line(out, "auto").split()[1], "1")  # root unknown: its own line

    def test_no_approvals_no_section(self):
        (self.root / ".ergon/tasks" / "runs" / "history.jsonl").write_text("")
        f = self.task_file("T-008")
        f.write_text(re.sub(r"^approved:.*$", "approved:", f.read_text(), flags=re.M))
        self.assertNotIn("approver signals", self.ergon("stats").stdout)
        self.assertNotIn("approver signals", self.ergon("stats", "--approvers").stdout)


class TestReport(Project):
    def test_report_sections(self):
        for n in "ABCD":
            self.ergon("new", "task", f"Task {n}", "--tier", "sonnet")
        for tid, st in (("T-001", "done"), ("T-002", "blocked")):
            f = self.task_file(tid)
            f.write_text(re.sub(r"^status: \w+$", f"status: {st}", f.read_text(), flags=re.M))
        f = self.task_file("T-002")
        f.write_text(f.read_text().rstrip() + "\n- 2026-11-08 dispatch: needs a decision\n")
        f = self.task_file("T-003")  # parked on a question; its last note is a policy note, not the question
        text = re.sub(r"^status: \w+$", "status: blocked\nasking: s-1", f.read_text(), flags=re.M)
        f.write_text(text.rstrip() + "\n- 2026-11-08 dispatch: asking: 2 question(s) below\n"
                     "- 2026-11-08 question: Which store should it use? [options: sqlite | json]\n"
                     "- 2026-11-08 question: Keep the old flag?\n"
                     "- 2026-11-08 policy: unrelated policy note\n")
        (self.root / "x.txt").write_text("x")
        subprocess.run(["git", "-C", str(self.root), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(self.root), "commit", "-qm", "Land it (T-001)"], check=True)
        time.sleep(1.1)  # git --since has one-second resolution
        out = self.ergon("report").stdout
        self.assertRegex(out, r"Landed\n  T-001  Task A\n      \w+ Land it \(T-001\)")
        self.assertRegex(out, r"Blocked\n  T-002  Task B\n      .*needs a decision\n\n")
        self.assertIn("Awaiting your answer\n  T-003  Task C  (`ergon answer T-003`)\n"
                      "      Q1 Which store should it use?  [sqlite | json]\n"
                      "      Q2 Keep the old flag?\n\n", out)
        self.assertNotIn("unrelated policy note", out)
        self.assertEqual(out.count("T-003"), 2)  # its row and its reply hint, not under Blocked
        self.assertRegex(out, r"Awaiting approval\n  1 proposed\n    -\s+medium\s+1")
        self.assertNotIn("Human tasks", out)
        self.assertNotIn("\nUsage\n", out)
        self.assertTrue((self.root / ".ergon/tasks" / ".report-last").exists())
        self.assertNotIn("Landed", self.ergon("report", "--since", "last").stdout)

    def test_report_gated_epic_merges(self):
        """T-450: verify rows with merged true, task null and an epic count as epic merge passes."""
        self.ergon("new", "task", "A", "--tier", "sonnet")
        self.assertNotIn("Gated epic merges", self.ergon("report").stdout)

        def v(epic, ok, task=None, merged=True, rnd=None):
            r = {"at": "2026-11-03T10:00:00+00:00", "task": task, "epic": epic, "event": "verify",
                 "ok": ok, "layer": "runtime"}
            if merged:
                r["merged"] = True
            if rnd:
                r["round"] = rnd
            return r
        rows = [v("E-001", True),                            # green pass
                v("E-002", False), v("E-002", True, rnd=2),  # red, then fixed in round 2: one pass, red
                v("E-001", True, task="T-001"),              # a task's merge: not counted
                v("E-003", True, merged=False)]              # not a merge pass: not counted
        with (self.root / ".ergon/tasks" / "runs" / "history.jsonl").open("a") as h:
            h.write("".join(json.dumps(r) + "\n" for r in rows))
        self.assertIn("Gated epic merges\n  2 ran, 1 red (feeds the T-438 hold)", self.ergon("report").stdout)

    def test_report_blocked_clips_title_and_note_separately(self):
        self.ergon("new", "task", "T" * 150, "--tier", "sonnet")
        f = self.task_file("T-001")
        f.write_text(re.sub(r"^status: \w+$", "status: blocked", f.read_text(), flags=re.M).rstrip()
                     + "\n- 2026-11-08 dispatch: " + "n" * 150 + "\n")
        out = self.ergon("report").stdout
        lines = out.split("Blocked\n")[1].splitlines()
        self.assertTrue(lines[0].startswith("  T-001  TTT") and lines[0].endswith("…"))
        self.assertTrue(lines[1].startswith("      ") and "nnn" in lines[1] and lines[1].endswith("…"))
