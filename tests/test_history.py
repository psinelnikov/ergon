"""Tests for `ergon history` (split from test_ergon.py, T-436); shared fixtures live in test_ergon.py.

Run: python3 tests/run_parallel.py (in parallel), or python3 -m unittest discover -s tests
"""
import subprocess
import sys
import textwrap
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_ergon import DispatchProject, ERGON, approve_epic, check_incident, clean_env, events, has_repro_sandbox, history, sh, stamp  # noqa: E402
import test_dispatch  # noqa: E402


class TestHistory(DispatchProject):
    """<state>/runs/history.jsonl: one ordered row per event, from every process and thread."""
    config = DispatchProject.config.replace('worker_rules = ".ergon/WORKER.md"', 'worker_rules = ".ergon/WORKER.md"\n'
                                            '        verify = "true"\n        review = ["haiku"]\n        review_rounds = 0')

    def test_done_blocked_and_reviewed_sequences(self):
        self.ergon("new", "epic", "Small epic")
        approve_epic(self)  # a human approves the brief, which opens it (T-098)
        self.ergon("new", "task", "Plain", "--tier", "sonnet", "--epic", "E-001", "--touches", "p.py")
        self.ergon("new", "task", "Stuck", "--tier", "opus", "--touches", "s.py")
        self.ergon("new", "task", "Checked", "--tier", "haiku", "--source", "TODO.md:3", "--touches", "c.py")
        code, out = test_dispatch.TestAccept.human(self, "approve", "T-001", "T-002", "T-003")
        self.assertEqual(code, 0, out)
        self.env["FAKE_RESULT_HARD"] = "RESULT: blocked \u2014 needs the prod password"
        out = self.ergon("dispatch", "--jobs", "3").stdout
        self.assertEqual([self.status(t) for t in ("T-001", "T-002", "T-003")], ["done", "blocked", "done"], out)
        rows = history(self.root)

        self.assertEqual(events(self.root, "T-001"),
                         ["created", "approved", "ordered", "dispatched", "worker_end", "verify", "landed"])
        # the fake worker commits, then blocks, so it gets the quit round first (T-828)
        self.assertEqual(events(self.root, "T-002"),
                         ["created", "approved", "ordered", "dispatched", "worker_end", "dispatched", "worker_end",
                          "blocked"])
        # T-003 lands on main before E-001 finishes into it, or after, merging main in first (T-196)
        self.assertIn(events(self.root, "T-003"),
                      [["created", "approved", "ordered", "dispatched", "worker_end", "verify", "review", "landed"],
                       ["created", "approved", "ordered", "dispatched", "worker_end", "verify", "review", "merged_base", "verify",
                        "landed"]])
        self.assertEqual(events(self.root, "T-004"), ["created"])  # the human task T-002 asked for
        # the epic verifies again when it merges main in first (T-196), so both orders are fine
        # an epic's own window_call rows hold its calls' window readings, not its steps (T-757, T-820)
        self.assertIn([r["event"] for r in rows if r["task"] is None and r["event"] != "window_call"],
                      [["created", "approved", "epic_finished"],
                       ["created", "approved", "verify", "epic_finished"]])

        one = lambda tid, ev: next(r for r in rows if r["task"] == tid and r["event"] == ev)
        for r in rows:
            self.assertRegex(r["at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d\d:\d\d$")
        # a task's window_call rows name its epic too (T-820)
        self.assertEqual([r["epic"] for r in rows if r["task"] == "T-001" and r["event"] != "window_call"], ["E-001"] * 7)
        self.assertEqual({r["epic"] for r in rows if r["task"] == "T-001"}, {"E-001"})
        self.assertEqual({r["epic"] for r in rows if r["task"] in ("T-002", "T-003")}, {None})
        self.assertEqual(one("T-003", "created")["source"], "TODO.md:3")
        self.assertEqual(one("T-001", "approved")["by"], "Tester")
        d = one("T-003", "dispatched")
        # the row names the exact model that the fake CLI's lookup lists for haiku (T-858)
        self.assertEqual((d["tier"], d["model"], d["base"], d["branch"]), ("easy", "claude-haiku-5-5", "main", "task/T-003"))
        self.assertTrue(one("T-001", "dispatched")["base"].startswith("epic/E-001-"))
        w = one("T-003", "worker_end")
        self.assertEqual((w["verdict"], w["session"], w["cost"], w["tier"]), ("done", "s-1", 0.01, "easy"))
        self.assertIsInstance(w["seconds"], (int, float))
        self.assertRegex(w["log"], r"^.ergon/tasks/runs/T-003-\d{8}-\d{6}\.json$")
        self.assertTrue((self.root / w["log"]).exists())
        v = one("T-003", "verify")
        self.assertEqual((v["ok"], v["cmd"], v["log"]), (True, "true", None))
        rv = one("T-003", "review")
        self.assertEqual((rv["verdict"], rv["reviewer"], rv["cost"], rv["reason"]), ("pass", "medium", 0.02, None))
        self.assertTrue((self.root / rv["log"]).exists())
        landed = one("T-003", "landed")
        self.assertEqual(landed["base"], "main")
        self.assertRegex(landed["commit"], r"^[0-9a-f]{40}$")
        sh("git", "merge-base", "--is-ancestor", landed["commit"], "main", cwd=self.root)
        b = one("T-002", "blocked")
        self.assertEqual((b["reason"], b["asked"], b["session"]), ("needs the prod password", True, "s-1"))
        self.assertEqual(one("T-002", "worker_end")["verdict"], "blocked")
        made = one("T-004", "created")
        self.assertEqual((made["source"], made["tier"], made["by"]), ("T-002", "human", "blocked"))
        fin = next(r for r in rows if r["event"] == "epic_finished")
        self.assertEqual((fin["epic"], fin["task"]), ("E-001", None))
        self.assertEqual(sh("git", "log", "-1", "--format=%s", fin["commit"], cwd=self.root).stdout.strip(),
                         "Merge E-001: Small epic")
        sh("git", "merge-base", "--is-ancestor", fin["commit"], "main", cwd=self.root)
        # A worker's events come in order: nothing of a task after its landing or block.
        for tid, last in (("T-001", "landed"), ("T-002", "blocked"), ("T-003", "landed")):
            self.assertEqual(events(self.root, tid)[-1], last)

        # stats still reads the run files, and doesn't take history.jsonl for one.
        stats = self.ergon("stats").stdout
        rows_by_tier = {l.split()[0]: l.split() for l in stats.splitlines()
                        if l.startswith(("medium ", "hard ", "easy "))}
        self.assertEqual(rows_by_tier["easy"][:4], ["easy", "1", "1", "0"])
        self.assertNotRegex(" ".join(rows_by_tier["easy"]), r"\$\d")  # no cost column (T-821)
        self.assertIn("\n  easy    5h <1%, 7d <1%  (per run 5h <1%, 7d <1%)\n", stats)  # the run and its review
        self.assertEqual(rows_by_tier["hard"][:4], ["hard", "1", "0", "1"])
        self.assertNotIn("skipped", stats)

    @unittest.skipUnless(has_repro_sandbox(), "no REPRO sandbox here (none installed, or nested in a dispatched worker's, T-464): a review fail's REPRO can't rerun")
    def test_failed_verify_and_review(self):
        self.ergon("new", "task", "Red", "--tier", "sonnet", "--touches", "r.py")
        self.ergon("new", "task", "Vetoed", "--tier", "haiku", "--touches", "v.py")
        for t in ("T-001", "T-002"):
            stamp(self.task_file(t))
        f = self.task_file("T-001")
        f.write_text(f.read_text().replace("\ntier:", "\nverify: echo boom; exit 3\ntier:", 1))
        (self.root / ".ergon/config.toml").write_text("verify_rounds = 0\n" + (self.root / ".ergon/config.toml").read_text())
        self.env["FAKE_REVIEW"] = "REPRO: false\nREVIEW: fail \u2014 no tests"
        out = self.ergon("dispatch").stdout
        self.assertEqual([self.status("T-001"), self.status("T-002")], ["blocked", "blocked"], out)
        self.assertEqual(events(self.root, "T-001"), ["created", "dispatched", "worker_end", "verify", "incident", "blocked"])
        self.assertEqual(events(self.root, "T-002"),
                         ["created", "dispatched", "worker_end", "verify", "review", "incident", "blocked"])
        for r in history(self.root):
            if r["event"] == "incident":
                check_incident(self, r, {"T-001": "runtime", "T-002": "review"}[r["task"]], "")
        rows = history(self.root)
        v = next(r for r in rows if r["task"] == "T-001" and r["event"] == "verify")
        self.assertEqual((v["ok"], v["exit"]), (False, 3))
        self.assertIn("boom", (self.root / v["log"]).read_text())
        rv = next(r for r in rows if r["task"] == "T-002" and r["event"] == "review")
        self.assertEqual(rv["verdict"], "fail")
        self.assertIn("no tests", rv["reason"])
        b = next(r for r in rows if r["task"] == "T-002" and r["event"] == "blocked")
        self.assertFalse(b["asked"])

    def test_parallel_jobs_never_tear_a_row(self):
        for n in range(6):
            self.ergon("new", "task", f"Job {n}", "--tier", "sonnet", "--touches", f"j{n}.py")
            stamp(self.task_file(f"T-00{n + 1}"))
        self.env.update(FAKE_FOUND="|".join(f"Follow-up {i} — " + "why " * 300 for i in range(3)))
        # six landing at once, with the default remerge_rounds = 3: they take their passes in line (T-209)
        out = self.ergon("dispatch", "--jobs", "6").stdout
        self.assertIn("6/6 done", out)
        for n in range(1, 7):
            own = [r["event"] for r in history(self.root) if r["task"] == f"T-00{n}"
                   and r["event"] not in ("merged_base", "window_call") and not r.get("merged")]
            self.assertEqual(own, ["created", "dispatched", "worker_end", "verify", "landed"], out)
        self.assertEqual(sum(r["event"] == "created" and r.get("by") == "found" for r in history(self.root)), 18)

        # Many processes at once, each row far past PIPE_BUF: every line is still whole.
        writer = textwrap.dedent(f"""
            import sys
            sys.path.insert(0, {str(ERGON.parent)!r})
            from ergon import config, history
            config.configure({str(self.root)!r})
            n = int(sys.argv[1])
            for i in range(150):
                history.record("worker_end", {{"id": f"T-{{n:03d}}", "epic": None}}, i=i, reason=str(n) * 20000)
        """)
        procs = [subprocess.Popen([sys.executable, "-c", writer, str(n)], cwd=self.root, env=self.env)
                 for n in range(100, 108)]
        for p in procs:
            self.assertEqual(p.wait(), 0)
        rows = [r for r in history(self.root) if r.get("task") and r["task"] >= "T-100"]
        self.assertEqual(len(rows), 8 * 150)
        for r in rows:
            self.assertEqual(r["reason"], r["task"][2:].lstrip("0") * 20000)
        for n in range(100, 108):
            self.assertEqual([r["i"] for r in rows if r["task"] == f"T-{n}"], list(range(150)))

    def test_set_records_status_moves(self):
        """Work moved by hand or by an interactive agent, outside dispatch, leaves rows too."""
        self.ergon("new", "task", "Loose", "--tier", "sonnet")
        stamp(self.task_file("T-001"))
        self.ergon("set", "T-001", "status=doing", env=clean_env(CLAUDECODE="1"))
        self.ergon("set", "T-001", "status=blocked")
        self.ergon("set", "T-001", "tier=hard")  # no status change: no row
        self.ergon("set", "T-001", "status=ready")
        self.assertEqual(self.ergon("set", "T-001", "status=done", check=False).returncode, 1)  # refused: no row
        moves = [(r["from"], r["to"], r["by"], r["agent"]) for r in history(self.root) if r["event"] == "status"]
        self.assertEqual(moves, [("ready", "doing", "Tester", True), ("doing", "blocked", "Tester", False),
                                 ("blocked", "ready", "Tester", False)])
        self.assertEqual(events(self.root, "T-001"), ["created", "status", "status", "status"])

        # In an epic: the task's move, then the epic it completed.
        self.ergon("new", "epic", "Big thing")
        approve_epic(self)  # a human approves the brief, which opens it (T-098)
        self.ergon("new", "task", "Part one", "--tier", "sonnet", "--epic", "E-001")
        stamp(self.task_file("T-002"))
        wt = self.root / ".ergon" / "worktrees" / "E-001"
        self.ergon("start", "E-001")
        self.ergon("set", "T-002", "status=doing", cwd=wt)
        (wt / "part1.txt").write_text("x\n")
        sh("git", "add", "-A", cwd=wt)
        sh("git", "commit", "-qm", "Add part one (T-002)", cwd=wt)
        self.ergon("set", "T-002", "status=done", cwd=wt)
        rows = [r for r in history(self.root) if r["epic"] == "E-001"]
        self.assertEqual([(r["task"], r["event"], r.get("to")) for r in rows],
                         [(None, "created", None), (None, "approved", None), ("T-002", "created", None), ("T-002", "status", "doing"),
                          ("T-002", "status", "done"), (None, "epic_finished", None)])

    def test_unwritable_history_never_stops_a_command(self):
        runs = self.root / ".ergon/tasks" / "runs"
        runs.mkdir(parents=True, exist_ok=True)
        (runs / "history.jsonl").mkdir()  # can't be opened for append
        r = self.ergon("new", "task", "Still made", "--tier", "haiku")
        self.assertIn("couldn't record created", r.stderr)
        self.assertEqual(self.status("T-001"), "proposed")
