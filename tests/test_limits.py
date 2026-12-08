"""Tests for `ergon limits` (split from test_ergon.py, T-436); shared fixtures live in test_ergon.py.

Run: python3 tests/run_parallel.py (in parallel), or python3 -m unittest discover -s tests
"""
import datetime
import json
import re
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_ergon import ARGV_LOG_CLAUDE, DispatchProject, ERGON, approve_epic, dispatch_json, has_repro_sandbox, history, next_second, sh, skill_docs, stamp, wait_dispatch_json  # noqa: E402
import test_dispatch  # noqa: E402
import test_dispatch  # noqa: E402


class TestLimits(DispatchProject):
    def test_parse_reads_the_five_hour_window(self):
        from ergon import limits
        out = "\n".join(json.dumps(x) for x in (
            {"type": "system"},
            {"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": {
                "five_hour": {"utilization": 0.16, "resetsAt": 5}, "seven_day": {"utilization": 0.5, "resetsAt": 9}}}},
            {"type": "result", "total_cost_usd": 0.003}))
        self.assertEqual(limits.parse(out), {"utilization": 0.16, "resets_at": 5, "cost": 0.003,
                                             "seven_day": {"utilization": 0.5, "resets_at": 9}})  # T-329
        self.assertIsNone(limits.parse('{"type": "result", "total_cost_usd": 0.003}'))  # an API key: no window
        self.assertIsNone(limits.parse("not json"))

    def test_rate_pools_same_window_runs(self):
        from ergon import limits
        w = lambda b, a, cost, same=True: {"event": "window", "before": b, "after": a, "cost": cost, "same": same}
        self.assertEqual(limits.rate([]), (None, 0))
        per, n = limits.rate([w(0.10, 0.20, 2.0), w(0.20, 0.22, 0.5), w(0.5, 0.01, 3.0, same=False)])
        self.assertAlmostEqual(per, 12 / 2.5)  # (10 + 2) points over $2.50; the reset run gives no rate
        self.assertEqual(n, 2)

    def test_dispatch_prints_each_tasks_share_of_the_window(self):
        for n in "AB":
            self.ergon("new", "task", f"Job {n}", "--tier", "sonnet")
            stamp(self.task_file("T-001" if n == "A" else "T-002"))
        self.env.update(FAKE_FIVE_HOUR="0.10|0.14", FAKE_PROBES=str(Path(self.tmp.name) / "probes"))
        out = self.ergon("dispatch").stdout
        self.assertIn("5-hour limit: 10% → 14% over this run (+4 points", out)
        self.assertIn("200.0% per $ (measured over 1 run)", out)  # 4 points over 2 x $0.01
        self.assertRegex(out, r"T-001  done\s+\$0\.01  ≈   2\.0% of the 5-hour limit  Job A")
        rows = [r for r in history(self.root) if r["event"] == "window"]
        self.assertEqual([(r["before"], r["after"], r["cost"], r["same"]) for r in rows], [(0.10, 0.14, 0.02, True)])
        self.assertEqual((Path(self.tmp.name) / "probes").read_text(), "pp")  # one before, one after
        stats = self.ergon("stats").stdout
        self.assertIn("5h%", stats)
        self.assertRegex(stats, r"sonnet .* 4\.0%\s+2\.0%")

    def test_a_reset_window_gives_no_rate(self):
        self.ergon("new", "task", "Job", "--tier", "sonnet")
        stamp(self.task_file("T-001"))
        self.env.update(FAKE_FIVE_HOUR="0.90|0.02", FAKE_RESETS_1="1794953400",
                        FAKE_PROBES=str(Path(self.tmp.name) / "probes"))
        out = self.ergon("dispatch").stdout
        self.assertIn("the window reset during the run", out)
        self.assertNotIn("per $", out)

    def test_no_window_or_probes_off_prints_nothing(self):
        self.ergon("new", "task", "Job", "--tier", "sonnet")
        stamp(self.task_file("T-001"))
        probes = Path(self.tmp.name) / "probes"
        self.env.update(FAKE_PROBES=str(probes))
        out = self.ergon("dispatch").stdout  # no FAKE_FIVE_HOUR: an API key
        self.assertNotIn("5-hour", out)
        self.assertEqual(probes.read_text(), "p")  # no window before, so no probe after
        cfg = self.root / ".ergon.toml"  # top level: appended, it would land in [[companion]]
        cfg.write_text("limit_probe = false\n" + cfg.read_text())
        self.ergon("new", "task", "Job 2", "--tier", "sonnet")
        stamp(self.task_file("T-002"))
        self.env.update(FAKE_FIVE_HOUR="0.10|0.14")
        out = self.ergon("dispatch").stdout
        self.assertEqual(self.status("T-002"), "done", out)
        self.assertNotIn("5-hour", out)
        self.assertEqual(probes.read_text(), "p")


class TestBudgetCap(DispatchProject):
    """T-329: budget_cap in .ergon.toml caps what dispatch spends over a rolling span, read back
    from the history's cost rows so a restart can't reset it; --watch gives every call a budget."""

    def setUp(self):
        super().setUp()
        self.hist = self.root / "tasks" / "runs" / "history.jsonl"

    def cfg(self, *lines):
        cfg = self.root / ".ergon.toml"  # top level: appended, it would land in [[companion]]
        cfg.write_text("".join(l + "\n" for l in lines) + cfg.read_text())

    def tasks(self, n):
        for i in range(1, n + 1):
            self.ergon("new", "task", f"Job {i}", "--tier", "sonnet", "--touches", f"j{i}.txt")
            stamp(self.task_file(f"T-{i:03d}"))

    def rows(self, *rows):
        """Append history rows: (hours ago, event, fields)."""
        import datetime
        self.hist.parent.mkdir(parents=True, exist_ok=True)
        with open(self.hist, "a") as f:
            for ago, event, fields in rows:
                at = (datetime.datetime.now().astimezone() - datetime.timedelta(hours=ago)).isoformat(timespec="seconds")
                f.write(json.dumps(dict({"at": at, "task": None, "epic": None, "event": event}, **fields)) + "\n")

    def statuses(self, n):
        return [self.status(f"T-{i:03d}") for i in range(1, n + 1)]

    def test_budget_cap_reads(self):
        from ergon import config as C
        self.assertEqual(C.budget_cap(20), {"amount": 20.0, "unit": "usd", "window": "24h", "text": "$20.00"})
        self.assertEqual(C.budget_cap("20%")["window"], "5h")
        self.assertEqual(C.budget_cap("12.5% / 5h")["amount"], 12.5)
        self.assertEqual((C.budget_cap("20%/7d")["unit"], C.budget_cap("20%/7d")["window"]), ("pct", "7d"))
        self.assertIsNone(C.budget_cap(None))
        for bad in (0, -1, True, "20", "$20", "120%", "0%", "20%/1d", "abc"):
            with self.assertRaises(C.NotConfigured, msg=bad):
                C.budget_cap(bad)
        self.cfg('budget_cap = "lots"')
        r = self.ergon("dispatch", "--dry-run", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("budget_cap is USD", r.stdout + r.stderr)

    def test_spend_counts_dispatchs_calls_once(self):
        from ergon import history as H
        rows = [{"at": "2026-11-30T10:00:00+00:00", "event": e, "cost": 1.0, **extra} for e, extra in (
            ("worker_end", {}), ("review", {}), ("breakdown", {"by": "dispatch"}), ("learned", {"by": "dispatch"}),
            ("prepped", {}), ("diagnosed", {}), ("diagnose_failed", {}),
            ("breakdown", {"by": "breakdown"}), ("learned", {"by": "learn"}),  # hand-run: not dispatch's
            ("window", {}), ("graded", {}), ("filled", {}), ("tagged", {}))]  # sums, or prep's steps again
        rows.append({"at": "2026-11-30T09:59:59+00:00", "event": "worker_end", "cost": 5.0})  # before `since`
        rows.append({"at": "garbled", "event": "worker_end", "cost": 5.0})
        since = H.epoch("2026-11-30T10:00:00+00:00")
        self.assertEqual(sum(c for _, c in H.spend(rows, since)), 7.0)

    def test_a_restarted_dispatch_launches_nothing_past_the_cap(self):
        self.cfg("budget_cap = 1")
        self.tasks(3)
        # what an earlier dispatch spent, an hour or two ago, before it crashed
        self.rows((1, "worker_end", {"cost": 0.6}), (1.5, "review", {"cost": 0.35}),
                  (2, "learned", {"by": "learn", "cost": 5.0}),  # `ergon learn` by hand: not dispatch's
                  (30, "worker_end", {"cost": 9.0}))  # out of the 24 hours
        dry = self.ergon("dispatch", "--dry-run", "--budget", "0.1").stdout
        self.assertIn("budget_cap $1.00 (no % figure: no measured rate of the 5-hour window yet), counted over "
                      "the last 24 hours (rolling, from the history): spent $0.95, left $0.05; nothing launches "
                      "until about ", dry)
        out = self.ergon("dispatch", "--budget", "0.1").stdout  # $0.05 left: one call's $0.10 could cross it
        self.assertEqual(self.statuses(3), ["ready"] * 3, out)
        self.assertIn("capped   budget_cap $1.00", out)
        self.assertIn("Not launched: T-001, T-002, T-003", out)
        self.assertNotIn("dispatched", [r["event"] for r in history(self.root)])
        # no --budget: it launches while anything is left; each worker costs $0.01
        self.rows((1, "worker_end", {"cost": 0.035}))  # $0.985 spent
        out = self.ergon("dispatch", "--jobs", "1").stdout
        self.assertEqual(self.statuses(3), ["done", "done", "ready"], out)  # $0.995, then $1.005: stop
        self.assertIn("spent $1.00, left $0.00", out)

    def test_reaching_the_cap_is_in_the_status_file(self):  # T-330
        self.cfg("budget_cap = 1")
        self.tasks(1)
        self.rows((23.99, "worker_end", {"cost": 0.99}))  # frees in about 36 seconds
        p = subprocess.Popen([sys.executable, str(ERGON), "dispatch", "--watch", "--interval", "0.2",
                              "--budget", "0.1"], cwd=self.root, env=self.env, text=True,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            rec = wait_dispatch_json(self.root, lambda r: r["state"] == "paused", p)
        finally:
            p.send_signal(signal.SIGINT)
        out = p.communicate(timeout=30)[0]
        self.assertEqual(rec["why"], "cap", out)
        self.assertAlmostEqual(rec["until"], time.time() + 36, delta=15)
        self.assertAlmostEqual(rec["cap_left"], 0.01)
        self.ergon("dispatch", "--budget", "0.1")
        rec = dispatch_json(self.root)
        self.assertEqual((rec["state"], rec["why"]), ("stopped", "cap"))

    def test_old_spend_leaves_the_span(self):
        self.cfg("budget_cap = 1")
        self.rows((23.99, "worker_end", {"cost": 0.99}))
        from ergon import budget as D, config as C
        C.configure(self.root)
        st = D.cap_state(need=0.1)
        self.assertFalse(st["ok"])
        self.assertAlmostEqual(st["frees"], time.time() + 36, delta=10)  # when that row is 24 hours old
        self.assertTrue(D.cap_state(need=0.1, now=time.time() + 60)["ok"])

    def test_running_calls_hold_their_limits(self):
        """T-509: jobs 3, cap 100, 95 spent: the three calls running at once get $5 between them,
        not $5 (with a per-call budget) or $100 (without) each. A call's cost reaches the history
        only as it ends, so meanwhile its limit counts as held."""
        import argparse
        import threading
        from ergon import budget as D, config as C
        self.cfg("budget_cap = 100")
        self.rows((1, "worker_end", {"cost": 95.0}))
        C.configure(self.root)
        for per_call in (None, 5):
            holds = D.Holds(3)
            state = lambda: D.cap_state(need=per_call or 0, held=holds.total())
            args = argparse.Namespace(budget=per_call, holds=holds, left=lambda: state()["left"])
            self.assertTrue(state()["ok"])  # one scan launches all three
            got, together = [], threading.Barrier(3)

            def call():
                got.append(D.call_budget(args))
                together.wait(timeout=10)  # all three hold at once, as three running workers do
            threads = [threading.Thread(target=call) for _ in range(3)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(len(got), 3, per_call)
            self.assertTrue(all(g >= 0.01 for g in got), got)
            self.assertLessEqual(sum(got), 5.0 + 1e-9, (per_call, got))
            self.assertAlmostEqual(holds.total(), sum(got))
            st = state()
            self.assertFalse(st["ok"])  # nothing more launches while they run
            line = D.cap_line(st)  # the $95 row leaves the span in 23 hours; a call ending frees sooner
            self.assertIn(f"spent $95.00, held ${sum(got):.2f} by running calls, left $0.00; nothing launches "
                          "until about ", line)
            self.assertTrue(line.endswith(", as old spend leaves the span, or a running call ends"), line)
        # held alone covers the cap: no spend can age out, so only a call ending frees any
        self.assertTrue(D.cap_line(D.cap_state(held=100, rows=[])).endswith(
            "spent $0.00, held $100.00 by running calls, left $0.00; nothing launches until a running call ends"))
        holds = D.Holds(3)
        args = argparse.Namespace(budget=None, holds=holds, left=lambda: D.cap_state(held=holds.total())["left"])
        self.assertEqual(D.call_budget(args), 1.66)  # a third of $5
        self.assertEqual(D.call_budget(args), 1.66)  # the same thread's next call: its last one has ended
        holds.release()  # its job ended
        self.assertEqual(holds.total(), 0)

    def test_jobs_share_what_budget_cap_has_left(self):
        """T-509: a dispatch with jobs 3, cap 100 and 95 spent launches three workers, and the
        --max-budget-usd of the three, running at once, adds up to no more than the $5 left."""
        self.cfg("budget_cap = 100")
        self.tasks(3)
        self.rows((1, "worker_end", {"cost": 95.0}))
        bindir = Path(self.tmp.name) / "bin"
        (bindir / "claude").rename(bindir / "claude-fake")
        (bindir / "claude").write_text(ARGV_LOG_CLAUDE.replace("#!PYTHON", f"#!{sys.executable}"))
        (bindir / "claude").chmod(0o755)
        log, gate = Path(self.tmp.name) / "argv.jsonl", Path(self.tmp.name) / "go"
        self.env.update(ARGV_LOG=str(log), FAKE_HOLD=str(gate))  # each agent call waits for the gate
        workers = lambda: [a for a in (json.loads(l)["argv"] for l in (log.read_text().splitlines()
                                                                         if log.exists() else []))
                           if "--agent" in a and a[a.index("--agent") + 1] == "task-sonnet"]
        p = subprocess.Popen([sys.executable, str(ERGON), "dispatch", "--jobs", "3"], stdin=subprocess.DEVNULL,
                             cwd=self.root, env=self.env, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            end = time.time() + 60
            while len(workers()) < 3:  # all three running at once
                if time.time() > end or p.poll() is not None:
                    p.kill()
                    self.fail(f"saw {len(workers())} workers: {p.communicate()[0]}")
                time.sleep(0.1)
            running = workers()
        finally:
            gate.touch()
        out = p.communicate(timeout=60)[0]
        for a in running:
            self.assertIn("--max-budget-usd", a, out)
        limits = [float(a[a.index("--max-budget-usd") + 1]) for a in running]
        self.assertLessEqual(sum(limits), 5.0, (limits, out))
        self.assertEqual(self.statuses(3), ["done"] * 3, out)

    def window(self, before, after, cost, week=None):
        fields = {"before": before, "after": after, "resets_at": 1, "cost": cost, "same": True}
        if week:
            fields.update(week_before=week[0], week_after=week[1], week_resets_at=2, week_same=True)
        return (10, "window", fields)

    def test_a_percent_cap_stops_at_its_share_of_the_window(self):
        self.cfg('budget_cap = "10%"')
        self.tasks(3)
        # measured: 20 points of the 5-hour window per $, so 10% is $0.50
        self.rows(self.window(0.10, 0.30, 1.0), (4, "worker_end", {"cost": 0.484}),
                  (6, "worker_end", {"cost": 3.0}))  # out of the 5 hours
        dry = self.ergon("dispatch", "--dry-run").stdout
        self.assertIn("budget_cap 10% of the 5-hour window (≈ $0.50 at 20.0% per $), counted over the last 5 hours "
                      "(rolling, from the history): spent $0.48 (≈ 9.7%), left $0.02 (≈ 0.3%)", dry)
        self.env.update(FAKE_FIVE_HOUR="0.5")
        out = self.ergon("dispatch", "--jobs", "1").stdout
        self.assertEqual(self.statuses(3), ["done", "done", "ready"], out)  # $0.494 < $0.50, then $0.504: stop

    def test_a_weekly_percent_cap(self):
        self.cfg('budget_cap = "2%/7d"')
        self.tasks(2)
        # the weekly window: 5 points per $, so 2% is $0.40
        self.rows(self.window(0.10, 0.30, 1.0, week=(0.10, 0.15)), (72, "worker_end", {"cost": 0.34}),
                  (24 * 8, "worker_end", {"cost": 3.0}))  # out of the 7 days
        dry = self.ergon("dispatch", "--dry-run", "--budget", "0.1").stdout
        self.assertIn("budget_cap 2% of the weekly window (≈ $0.40 at 5.0% per $), counted over the last 7 days", dry)
        self.assertIn("spent $0.34 (≈ 1.7%), left $0.06 (≈ 0.3%); nothing launches", dry)
        self.env.update(FAKE_FIVE_HOUR="0.5")
        r = self.ergon("dispatch", "--budget", "0.1", check=False)  # the login reports no weekly window
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('budget_cap = "2%/7d" is a share of the weekly window of your plan, but this login reports '
                      'no such window', r.stdout + r.stderr)
        self.env.update(FAKE_SEVEN_DAY="0.2")
        out = self.ergon("dispatch", "--budget", "0.1").stdout
        self.assertEqual(self.statuses(2), ["ready", "ready"], out)
        self.assertIn("capped   budget_cap 2% of the weekly window", out)
        cfg = self.root / ".ergon.toml"
        cfg.write_text(cfg.read_text().replace('"2%/7d"', '"3%/7d"'))  # $0.60: room for both
        out = self.ergon("dispatch", "--budget", "0.1", "--jobs", "1").stdout
        self.assertEqual(self.statuses(2), ["done", "done"], out)
        row = [r for r in history(self.root) if r["event"] == "window"][-1]  # this run's, the weekly window too
        self.assertEqual((row["week_before"], row["week_after"], row["week_same"]), (0.2, 0.2, True))

    def test_a_percent_cap_on_an_api_key_is_refused(self):
        self.cfg('budget_cap = "20%"')
        self.tasks(1)
        r = self.ergon("dispatch", check=False)  # no FAKE_FIVE_HOUR: no window, as on an API key
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("this login reports no such window (an API key has none, so a % cap means nothing there)",
                      r.stdout + r.stderr)
        self.assertEqual(self.status("T-001"), "ready")
        self.env.update(FAKE_FIVE_HOUR="0.5")  # a window, but no run has measured a rate yet
        r = self.ergon("dispatch", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("no run has measured what a dollar is in it yet", r.stdout + r.stderr)
        cfg = self.root / ".ergon.toml"
        cfg.write_text("limit_probe = false\n" + cfg.read_text())
        r = self.ergon("dispatch", check=False)
        self.assertIn("limit_probe = false turns off the reading that measures it", r.stdout + r.stderr)
        self.assertEqual(self.status("T-001"), "ready")

    def test_watch_runs_on_budget_cap_alone_and_waits_when_it_is_spent(self):
        import signal
        r = self.ergon("dispatch", "--watch", check=False)  # no cap at all: refused as before
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("--budget-total", r.stdout + r.stderr)
        self.cfg("budget_cap = 0.025")
        self.tasks(4)
        p = subprocess.Popen([sys.executable, str(ERGON), "dispatch", "--watch", "--interval", "0.2", "--jobs", "1"],
                             cwd=self.root, env=self.env, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        test_dispatch.TestDispatch.wait_status(self, "T-003", "done", p)
        time.sleep(1.5)  # several scans: $0.03 is spent, so T-004 waits, and the watch doesn't end
        self.assertIsNone(p.poll())
        self.assertEqual(self.status("T-004"), "ready")
        p.send_signal(signal.SIGINT)
        out = p.communicate(timeout=30)[0]
        self.assertIn("capped   budget_cap $0.03", out)
        self.assertIn("left $0.00; nothing launches until about ", out)

    def test_every_call_under_watch_passes_a_budget(self):
        import signal
        self.cfg("budget_call = 0.5", 'review = ["sonnet"]', "learn = true", "journal = true", 'prep = ["fill"]')
        cfg = self.root / ".ergon.toml"
        cfg.write_text(cfg.read_text().replace("journal = false\n", "").replace("prep = []\n", ""))
        bindir = Path(self.tmp.name) / "bin"
        (bindir / "claude").rename(bindir / "claude-fake")
        (bindir / "claude").write_text(ARGV_LOG_CLAUDE.replace("#!PYTHON", f"#!{sys.executable}"))
        (bindir / "claude").chmod(0o755)
        log = Path(self.tmp.name) / "argv.jsonl"
        self.env.update(ARGV_LOG=str(log), FAKE_FIVE_HOUR="0.1|0.2")
        sh("git", "commit", "-qam", "config", cwd=self.root)
        self.ergon("new", "epic", "Ship")  # E-001: its last task lands, so it finishes and gets a journal entry
        approve_epic(self)
        self.ergon("new", "task", "Thing", "--tier", "sonnet", "--epic", "E-001", "--touches", "a.txt")
        stamp(self.task_file("T-001"))
        self.ergon("new", "epic", "Later")  # E-002: approved, no tasks: a breakdown
        approve_epic(self, "E-002")
        self.ergon("new", "task", "Vague", "--tier", "sonnet")  # T-002: proposed with blank parts: prep's fill
        d = self.root / "tasks" / "runs" / "incidents"  # an uncited incident: learn
        d.mkdir(parents=True, exist_ok=True)
        (d / "T-009-20261101-120000.json").write_text(json.dumps(
            {"task": "T-009", "layer": "review", "reason": "bare except", "log": None, "base": "x", "tip": "y",
             "tier": "sonnet"}))
        calls = lambda: [json.loads(l) for l in log.read_text().splitlines()] if log.exists() else []

        def kind(c):
            a = c["argv"]
            if "--agent" in a:
                return a[a.index("--agent") + 1]
            if "--max-turns" in a:
                return "probe"
            if "--strict-mcp-config" in a:
                return "fill"
            return "journal" if "journal entry" in c["stdin"] else "learn" if "incident" in c["stdin"] else "other"
        p = subprocess.Popen([sys.executable, str(ERGON), "dispatch", "--watch", "--interval", "0.2",
                              "--budget-total", "5", "--jobs", "4"], stdin=subprocess.DEVNULL,
                             cwd=self.root, env=self.env, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        want = {"task-sonnet", "task-review", "task-breakdown", "probe", "fill", "learn"}
        end = time.time() + 60
        while not want <= {kind(c) for c in calls()} or self.status("T-001") != "done":
            if time.time() > end or p.poll() is not None:
                p.kill()
                self.fail(f"saw {sorted({kind(c) for c in calls()})}: {p.communicate()[0]}")
            time.sleep(0.1)
        time.sleep(0.5)
        p.send_signal(signal.SIGINT)
        out = p.communicate(timeout=60)[0]
        self.assertEqual(p.returncode, 0, out)
        seen = {}
        for c in calls():
            a = c["argv"]
            self.assertIn("--max-budget-usd", a, (kind(c), a))
            seen.setdefault(kind(c), set()).add(a[a.index("--max-budget-usd") + 1])
        self.assertTrue(want | {"journal"} <= set(seen), (sorted(seen), out))
        self.assertEqual(seen["probe"], {"0.25"})
        for k in want | {"journal"}:
            if k != "probe":
                self.assertEqual(seen[k], {"0.5"}, k)  # budget_call, as no --budget was given

    def test_docs_and_help_name_budget_cap(self):
        flat = lambda t: " ".join(t.split())
        for doc, raw in (("docs/dispatch.md", (ERGON.parent / "docs/dispatch.md").read_text()), ("SKILL.md", skill_docs())):
            text = flat(raw)
            for word in ("budget_cap", "budget_call", '"20%/7d"', "rolling"):
                self.assertIn(word, text, (doc, word))
        helptext = flat(self.ergon("-h").stdout)
        self.assertIn("budget_cap", helptext)
        self.assertIn("budget_call", helptext)


class TestUsageLimitShapes(unittest.TestCase):
    """T-166: the shapes a stop by the plan's usage limit takes in `claude -p --output-format json`."""
    LISBON = "You've hit your 5-hour limit · resets 10pm (Europe/Lisbon)"

    def setUp(self):
        from ergon import limits
        self.limits = limits

    def at(self, *when, tz=None):
        import datetime
        return datetime.datetime(*when, tzinfo=tz).timestamp()

    def test_each_shape_is_a_limit_stop(self):
        from zoneinfo import ZoneInfo
        lisbon = ZoneInfo("Europe/Lisbon")
        now = self.at(2026, 11, 18, 12, 0, tz=lisbon)
        local_now = self.at(2026, 11, 18, 12, 0)
        shapes = [  # (the result, its reset, `now` to read it at)
            # what dispatch's own run logs hold: is_error, subtype success, a 429
            ({"type": "result", "subtype": "success", "is_error": True, "terminal_reason": "api_error",
              "api_error_status": 429, "num_turns": 16, "total_cost_usd": 0.67, "result": self.LISBON},
             self.at(2026, 11, 18, 22, 0, tz=lisbon), now),
            ({"is_error": True, "api_error_status": 429, "result": "You've hit your 5-hour limit · resets 6:30pm (Europe/Lisbon)"},
             self.at(2026, 11, 18, 18, 30, tz=lisbon), now),
            ({"is_error": True, "result": "You've hit your limit · resets 3pm (America/New_York)"},
             self.at(2026, 11, 18, 15, 0, tz=ZoneInfo("America/New_York")), now),
            ({"is_error": True, "result": "5-hour limit reached ∙ resets 6:30pm"},
             self.at(2026, 11, 18, 18, 30), local_now),
            ({"is_error": True, "result": "You've hit your weekly limit · resets Nov 21, 3pm (Europe/Lisbon)"},
             self.at(2026, 11, 21, 15, 0, tz=lisbon), now),
            # an older Claude Code: no error flag, the reset as epoch seconds
            ({"type": "result", "subtype": "success", "is_error": False, "result": "Claude AI usage limit reached|1794935400"},
             1794935400, now),
            # a time already past (by more than the hour's slack) is tomorrow's
            ({"is_error": True, "result": "You've hit your 5-hour limit · resets 9am (Europe/Lisbon)"},
             self.at(2026, 11, 19, 9, 0, tz=lisbon), now),
        ]
        for d, reset, at in shapes:
            got = self.limits.stop(d, now=at)
            self.assertIsNotNone(got, d)
            self.assertEqual(got["text"], d["result"])
            self.assertEqual(got["resets_at"], int(reset), d)
        got = self.limits.stop({"is_error": True, "api_error_status": 429, "result": "You've hit your limit"})
        self.assertEqual(got, {"text": "You've hit your limit", "resets_at": None})  # dispatch asks probe(), then waits 30 min

    def test_an_ordinary_error_or_reply_is_not(self):
        for d in ({"is_error": True, "subtype": "error_during_execution", "result": "boom"},
                  {"is_error": True, "subtype": "error_max_turns", "result": ""},
                  {"is_error": True, "api_error_status": 429,
                   "result": 'API Error: 429 {"type":"error","error":{"type":"rate_limit_error","message":"slow down"}}'},
                  {"is_error": True, "api_error_status": 529, "result": "API Error: 529 Overloaded"},
                  {"result": "Parked tasks the 5-hour limit reached.\nRESULT: done"},
                  {"result": "I raised the limit reached by the cache, see notes. " * 5},
                  {"result": None}, "not a dict"):
            self.assertIsNone(self.limits.stop(d), d)

    def test_when_to_try_again(self):  # the message's reset, else probe()'s, else 30 minutes; never one gone by
        orig = self.limits.probe
        try:
            self.limits.probe = lambda: None
            self.assertEqual(self.limits.resets_at({"resets_at": 5000}, now=1000), 5000)
            self.assertEqual(self.limits.resets_at({"resets_at": None}, now=1000), 1000 + 30 * 60)
            self.assertEqual(self.limits.resets_at({"resets_at": 900}, now=1000), 1000 + 30 * 60)
            self.limits.probe = lambda: {"utilization": 1.0, "resets_at": 4000, "cost": 0}
            self.assertEqual(self.limits.resets_at({"resets_at": None}, now=1000), 4000)
            self.limits.probe = lambda: {"utilization": 0.2, "resets_at": 500, "cost": 0}
            self.assertEqual(self.limits.resets_at({"resets_at": None}, now=1000), 1000 + 30 * 60)
        finally:
            self.limits.probe = orig

    def test_mark_round_trip(self):
        from ergon import tasks
        at = 1795039200
        mark = f"{self.limits.iso(at)} fix 2"
        self.assertEqual(mark, "2026-11-18T22:00:00Z fix 2")
        self.assertEqual(tasks.limited_mark(mark), (at, "fix 2"))
        self.assertEqual(tasks.limited({"status": "blocked", "limited": mark}), (at, "fix 2"))
        self.assertIsNone(tasks.limited({"status": "ready", "limited": mark}))
        for bad in ("soon worker", "2026-11-18T22:00:00Z", "2026-11-18T22:00:00Z lunch", "2026-11-18 worker"):
            self.assertIsNone(tasks.limited_mark(bad), bad)


class TestOutageShapes(unittest.TestCase):
    """T-552: a call that never reached the API (no network, DNS down) is told apart from both the
    plan's usage limit and an ordinary worker failure."""
    ENOTFOUND = "API Error: Can't reach the API server — check your internet or DNS (ENOTFOUND)"

    def setUp(self):
        from ergon import limits
        self.limits = limits

    def test_each_shape_is_an_outage_and_no_limit_stop(self):
        shapes = [  # what the 2026-12-04 outage left in dispatch's logs (tasks/runs/T-509-20261204-195145.json)
            {"type": "result", "subtype": "success", "is_error": True, "terminal_reason": "api_error",
             "api_error_status": None, "api_error": "connection_failed", "total_cost_usd": 0, "num_turns": 1,
             "result": self.ENOTFOUND},
            {"is_error": True, "api_error": "connection_failed", "result": ""},  # the flag alone
            {"is_error": True, "result": "API Error: Can’t reach the API server"},  # no flag: the message alone
            {"is_error": True, "result": "API Error: Connection error."},
            {"is_error": True, "result": "API Error: Connection error. (ECONNREFUSED)"},
            {"is_error": True, "api_error_status": None, "result": "API Error: request failed: getaddrinfo EAI_AGAIN api.anthropic.com"},
        ]
        for d in shapes:
            self.assertIsNotNone(self.limits.unreachable(d), d)
            self.assertIsNone(self.limits.stop(d), d)
        self.assertEqual(self.limits.unreachable(shapes[0]), {"text": self.ENOTFOUND})
        self.assertEqual(self.limits.unreachable(shapes[1]), {"text": "connection_failed"})

    def test_a_limit_an_overload_or_an_ordinary_error_is_not(self):
        for d in ({"is_error": True, "api_error_status": 429, "result": "You've hit your 5-hour limit · resets 10pm"},
                  {"is_error": True, "api_error_status": 429,
                   "result": 'API Error: 429 {"type":"error","error":{"type":"rate_limit_error","message":"slow down"}}'},
                  {"is_error": True, "api_error_status": 529, "result": "API Error: 529 Overloaded"},
                  {"is_error": True, "api_error_status": 500, "api_error": "connection_failed", "result": "API Error: 500"},
                  {"is_error": True, "subtype": "error_during_execution", "result": "boom"},
                  {"is_error": True, "subtype": "error_max_turns", "result": ""},
                  {"is_error": False, "result": self.ENOTFOUND},  # a reply that quotes one isn't one
                  {"is_error": True, "result": "Ran the tests.\n" + self.ENOTFOUND},
                  {"result": "I fixed the ECONNREFUSED retry.\nRESULT: done"}, {"result": None}, "not a dict"):
            self.assertIsNone(self.limits.unreachable(d), d)
        self.assertTrue(self.limits.unreachable_text(f"review (opus) failed: reviewer errored (success): {self.ENOTFOUND}"))
        self.assertFalse(self.limits.unreachable_text("verify (runtime gate) failed: ECONNREFUSED in test_db"))

    def test_reachable_reads_one_probe_and_ignores_limit_probe(self):
        orig = self.limits._probe_out
        seen = []

        def probe(lines):
            def out(always=False):
                seen.append(always)
                return None if lines is None else "\n".join(json.dumps(x) for x in lines)
            return out
        try:
            self.limits._probe_out = probe([{"type": "system"}, {"type": "result", "result": "ok", "is_error": False}])
            self.assertIs(self.limits.reachable(), True)
            self.limits._probe_out = probe([{"type": "result", "is_error": True, "api_error_status": 429,
                                             "result": "You've hit your limit"}])
            self.assertIs(self.limits.reachable(), True)  # the usage limit is an answer from the API
            self.limits._probe_out = probe([{"type": "result", "is_error": True, "api_error_status": None,
                                             "api_error": "connection_failed", "result": self.ENOTFOUND}])
            self.assertIs(self.limits.reachable(), False)
            self.limits._probe_out = probe(None)  # `claude` failed or timed out
            self.assertIsNone(self.limits.reachable())
        finally:
            self.limits._probe_out = orig
        self.assertEqual(set(seen), {True})  # probes even with `limit_probe = false`


# T-630: `ergon` with one ordering forced. A worker's limit mark is on disk before its future is done, so
# a scan's probe can set the pause first. This holds back the first `limited` result for one more scan.
PROBE_BEFORE_RESULT = """
import sys, time
sys.path.insert(0, sys.argv.pop(1))
from ergon import cli, dispatch
real, held = dispatch.wait, []

def wait(fs, **kw):
    done, rest = real(fs, **kw)
    limited = [f for f in done if isinstance(f.result(), tuple) and f.result()[1] == "limited"]
    if limited and not held:
        held.append(True)
        time.sleep(0.5)  # past --interval, so the next iteration scans (and probes) first
        return set(), set(fs)
    return done, rest

dispatch.wait = wait
cli.main()
"""


class TestUsageLimit(DispatchProject):
    """T-166: a task the usage limit stops parks `blocked` with a `limited:` mark; a scan at or
    after the reset restarts the step it stopped at."""

    def setUp(self):
        super().setUp()
        home = Path(self.tmp.name) / "home"
        home.mkdir()
        self.seen = Path(self.tmp.name) / "seen.jsonl"
        self.env.update(FAKE_SEEN=str(self.seen), HOME=str(home), FAKE_TRANSCRIPT_AGE="0",
                        FAKE_STOPS_FILE=str(Path(self.tmp.name) / "stops"),
                        FAKE_PROBE_LIMIT="1")  # the limit is real in this class: the probe reports it too
        self.env.pop("CLAUDE_CONFIG_DIR", None)
        self.ergon("new", "task", "Job", "--tier", "sonnet", "--touches", "a.py")
        stamp(self.task_file("T-001"))

    def limit_at(self, secs):
        """The fake's limit message, resetting `secs` from now (epoch seconds: exact in a test)."""
        at = int(time.time() + secs)
        self.env["FAKE_LIMIT_TEXT"] = f"Claude AI usage limit reached|{at}"
        return at

    def calls(self):
        return [json.loads(l) for l in self.seen.read_text().splitlines()] if self.seen.exists() else []

    def rows(self, event, tid="T-001"):
        return [r for r in history(self.root) if r["task"] == tid and r["event"] == event]

    def text(self, tid="T-001"):
        return self.task_file(tid).read_text()

    def mark(self, tid="T-001"):
        m = re.search(r"(?m)^limited: (.*)$", self.text(tid))
        return m and m[1]

    def reset_passes(self, tid="T-001"):
        """What the clock does: the mark's reset is now in the past."""
        f = self.task_file(tid)
        f.write_text(re.sub(r"(?m)^limited: \S+", "limited: 2026-01-01T00:00:00Z", f.read_text()))

    def clock(self, at):
        from ergon import limits
        return limits.clock(at)

    def test_worker_hit_parks_files_nothing_uses_no_round_then_resumes_after_the_reset(self):
        at = self.limit_at(3600)
        self.env["FAKE_STOPS"] = "limit|ok"
        out = self.ergon("dispatch", "--max", "6", "--escalate", "--until-done", "2").stdout
        self.assertEqual(self.status("T-001"), "blocked", out)
        self.assertEqual(self.mark(), time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at)) + " worker")
        self.assertIn("limited  T-001  its run stopped by the usage limit", out)
        self.assertIn(f"paused by the 5-hour limit until {self.clock(at)}: T-001", out)
        self.assertIn("1 stopped by the usage limit", out)
        self.assertFalse(list(self.root.glob("tasks/**/T-002*")))  # no human task
        self.assertEqual(self.rows("escalated"), [])  # --escalate doesn't retry it
        self.assertEqual(self.rows("blocked"), [])
        self.assertEqual([(r["verdict"], r.get("round")) for r in self.rows("worker_end")], [("limited", None)])
        self.assertEqual([r for r in self.rows("dispatched") if r.get("after")], [])  # no until-done round
        lim = self.rows("limited")
        self.assertEqual([(r["resets_at"], r["step"], r["session"], r["tier"]) for r in lim], [(at, "worker", "s-1", "sonnet")])
        self.assertIn("limited: the usage limit stopped its run (Claude AI usage limit reached|", self.text())
        self.assertIn("approved: Tester 2026-01-01", self.text())
        self.assertTrue((self.root / ".claude" / "worktrees" / "T-001").is_dir())
        self.assertIn(f"limited until {self.clock(at)}", self.ergon("board").stdout)
        self.ergon("check")

        # Before the reset a scan re-checks the limit with a probe (T-266): it still reports the
        # limit, so the task waits — the run launches nothing and names the probe's reset.
        out = self.ergon("dispatch", "--max", "6").stdout
        self.assertIn(f"probe: still limited until {self.clock(at)}", out)
        self.assertIn(f"paused by the 5-hour limit until {self.clock(at)}: T-001", out)
        self.assertIn(f"limited until {self.clock(at)}", self.ergon("dispatch", "--dry-run").stdout)
        self.assertEqual(self.status("T-001"), "blocked")
        self.assertEqual(len(self.calls()), 1)

        # After it, the scan moves it to doing and resumes the worker's session; it lands.
        self.reset_passes()
        self.assertIn("restarts its run (the usage limit has reset)", self.ergon("dispatch", "--dry-run").stdout)
        next_second()  # run logs are named to the second
        out = self.ergon("dispatch", "--max", "6").stdout
        self.assertEqual(self.status("T-001"), "done", out)
        self.assertIsNone(self.mark())
        self.assertIn("approved: Tester 2026-01-01", self.text())
        calls = self.calls()
        self.assertEqual([(c["agent"], c["resume"]) for c in calls], [("SONNET", None), ("SONNET", "s-1")])
        self.assertIn("The usage limit stopped your work on T-001 during its run", calls[1]["prompt"])
        self.assertEqual([(r["after"], r["step"]) for r in self.rows("dispatched") if r.get("after")], [("limit", "worker")])
        self.assertEqual([(r["after"], r["session"]) for r in self.rows("resumed")], [("limit", "s-1")])
        self.assertEqual([r.get("after") for r in self.rows("worker_end")], [None, "limit"])
        self.ergon("check")

    def test_a_scan_rechecks_the_limit_and_resumes_early(self):
        """T-266: a `limited:` mark's recorded reset can be stale — the login changed or the limit
        lifted early — so while anything waits on it a scan probes the limit and resumes the parked
        step when this login isn't limited."""
        at = self.limit_at(3600)
        self.env.update(FAKE_STOPS="limit|ok", FAKE_PROBES=str(Path(self.tmp.name) / "probes"))
        out = self.ergon("dispatch", "--max", "6").stdout
        self.assertEqual(self.status("T-001"), "blocked", out)
        self.assertTrue(self.mark())

        # the account was switched: the next scan's probe answers, so the mark's wait is stale
        self.env.pop("FAKE_PROBE_LIMIT")
        out = self.ergon("dispatch", "--max", "6").stdout
        self.assertIn("probe: this login isn't limited; resuming parked work", out)
        self.assertEqual(self.status("T-001"), "done", out)
        self.assertIsNone(self.mark())
        calls = self.calls()
        self.assertEqual([(c["agent"], c["resume"]) for c in calls], [("SONNET", None), ("SONNET", "s-1")])
        self.assertIn("The usage limit stopped your work on T-001 during its run", calls[1]["prompt"])
        self.assertEqual([(r["after"], r["step"]) for r in self.rows("dispatched") if r.get("after")],
                         [("limit", "worker")])
        self.assertEqual([(r["after"], r["session"]) for r in self.rows("resumed")], [("limit", "s-1")])
        self.ergon("check")

    def test_probes_off_keeps_the_plain_wait(self):
        """T-266: `limit_probe = false` leaves no way to re-check, so the wait is the mark's."""
        cfg = self.root / ".ergon.toml"
        cfg.write_text("limit_probe = false\n" + cfg.read_text())
        self.env.pop("FAKE_PROBE_LIMIT", None)
        probes = Path(self.tmp.name) / "probes"
        self.env["FAKE_PROBES"] = str(probes)
        at = self.limit_at(3600)
        self.env["FAKE_STOPS"] = "limit|ok"
        self.ergon("dispatch", "--max", "6")
        self.assertEqual(self.status("T-001"), "blocked")
        out = self.ergon("dispatch", "--max", "6").stdout
        self.assertIn(f"skipped  T-001  limited until {self.clock(at)}", out)
        self.assertEqual(self.status("T-001"), "blocked")
        self.assertFalse(probes.exists())

    def test_no_reset_in_the_message_waits_half_an_hour(self):
        self.env.update(FAKE_STOPS="limit", FAKE_LIMIT_TEXT="You've hit your limit")
        start = time.time()
        self.ergon("dispatch", "--max", "6")
        at = self.rows("limited")[0]["resets_at"]
        self.assertTrue(start + 29 * 60 <= at <= time.time() + 31 * 60, at - start)

    def test_the_run_launches_nothing_after_the_hit(self):
        self.ergon("new", "task", "Other", "--tier", "sonnet", "--touches", "b.py")
        stamp(self.task_file("T-002"))
        at = self.limit_at(3600)
        self.env["FAKE_STOPS"] = "limit|ok"
        out = self.ergon("dispatch", "--max", "6", "--jobs", "1").stdout
        statuses = sorted([self.status("T-001"), self.status("T-002")])
        self.assertEqual(statuses, ["blocked", "ready"], out)
        hit = "T-001" if self.status("T-001") == "blocked" else "T-002"
        self.assertEqual(len(self.calls()), 1)
        self.assertIn(f"nothing launches before {self.clock(at)}", out)
        self.assertIn(f"paused by the 5-hour limit until {self.clock(at)}: {hit}.", out)

    def test_a_limit_pause_is_in_the_status_file(self):  # T-330
        at = self.limit_at(3600)
        self.env["FAKE_STOPS"] = "limit|ok"
        p = subprocess.Popen([sys.executable, str(ERGON), "dispatch", "--watch", "--interval", "0.2",
                              "--budget-total", "5"], cwd=self.root, env=self.env, text=True,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            rec = wait_dispatch_json(self.root, lambda r: r["state"] == "paused", p)
        finally:
            p.send_signal(signal.SIGINT)
        out = p.communicate(timeout=30)[0]
        self.assertEqual((rec["why"], rec["until"]), ("usage limit", at), out)
        self.assertEqual((dispatch_json(self.root)["state"], dispatch_json(self.root)["why"]), ("stopped", "Ctrl-C"))
        self.ergon("dispatch", "--max", "6")  # a plain run the limit still holds ends on it
        rec = dispatch_json(self.root)
        self.assertEqual((rec["state"], rec["why"], rec["until"]), ("stopped", "usage limit", at))

    def test_watch_waits_for_the_reset_then_goes_on(self):
        import signal
        self.ergon("new", "task", "Other", "--tier", "sonnet", "--touches", "b.py")
        stamp(self.task_file("T-002"))
        self.env["FAKE_STOPS"] = "limit|ok"
        # T-341: the reset is 4s after the hit itself, not after the test's start, so a slow start under
        # the parallel runner can't put it in the past (which made dispatch wait RETRY_MINUTES instead)
        at_file = Path(self.tmp.name) / "limit_at"
        self.env.update(FAKE_LIMIT_IN="4", FAKE_LIMIT_AT=str(at_file))
        p = subprocess.Popen([sys.executable, "-c", PROBE_BEFORE_RESULT, str(ERGON.parent), "dispatch", "--watch", "--interval", "0.2", "--jobs", "1",
                              "--budget-total", "5"], cwd=self.root, env=self.env, text=True,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            for tid in ("T-001", "T-002"):
                test_dispatch.TestDispatch.wait_status(self, tid, "done", p, secs=60)
        finally:
            p.send_signal(signal.SIGINT)
        out = p.communicate(timeout=30)[0]
        # T-630: the ordering was forced (a scan's probe set the pause before the result was handled),
        # and the hit is still said, once
        self.assertIn("probe: still limited", out.partition("the usage limit is hit")[0], out)
        self.assertEqual(out.count("--watch waits for it"), 1, out)
        at = int(at_file.read_text())
        import datetime
        launches = [datetime.datetime.fromisoformat(r["at"]).timestamp()
                    for r in history(self.root) if r["event"] == "dispatched"]
        self.assertEqual(len(launches), 3, out)  # the hit, then both after the reset
        self.assertTrue(all(x >= at for x in launches[1:]), (launches, at))

    def test_reviewer_hit_reruns_only_the_review(self):
        cfg = self.root / ".ergon.toml"
        cfg.write_text('review = ["sonnet"]\nverify = "true"\n' + cfg.read_text())
        self.limit_at(3600)
        self.env["FAKE_REVIEWS"] = "LIMIT|REVIEW: pass"
        out = self.ergon("dispatch", "--max", "6").stdout
        self.assertEqual(self.status("T-001"), "blocked", out)
        self.assertTrue(self.mark().endswith(" review"), self.mark())
        self.assertIn("stopped by the usage limit", out)
        self.assertEqual([r["verdict"] for r in self.rows("review")], ["limited"])
        self.assertEqual(self.rows("incident"), [])  # not a finding
        self.assertFalse(list(self.root.glob("tasks/**/T-002*")))
        self.reset_passes()
        next_second()  # run logs are named to the second
        out = self.ergon("dispatch", "--max", "6").stdout
        self.assertEqual(self.status("T-001"), "done", out)
        self.assertEqual([c["agent"] for c in self.calls()], ["SONNET", "REVIEW", "REVIEW"])
        self.assertEqual([r["verdict"] for r in self.rows("review")], ["limited", "pass"])

    def test_reviewer_hit_carries_decided_lines(self):  # T-385
        cfg = self.root / ".ergon.toml"
        cfg.write_text('review = ["sonnet"]\nverify = "true"\n' + cfg.read_text())
        self.limit_at(3600)
        self.env.update(FAKE_REVIEWS="LIMIT|REVIEW: pass", FAKE_DECIDED="kept the name — it was there — a.py:1")
        out = self.ergon("dispatch", "--max", "6").stdout
        self.assertEqual(self.rows("limited")[0]["decided"], [["kept the name", "it was there", "a.py:1"]], out)
        self.reset_passes()
        next_second()  # run logs are named to the second
        out = self.ergon("dispatch", "--max", "6").stdout
        self.assertEqual(self.status("T-001"), "done", out)
        review = [c for c in self.calls() if c["agent"] == "REVIEW"][-1]["prompt"]
        self.assertIn("- DECIDED: kept the name — it was there — a.py:1\n", review)
        self.assertEqual(len(self.rows("decided")), 1)  # the review rerun runs no worker

    @unittest.skipUnless(has_repro_sandbox(), "no REPRO sandbox here (none installed, or nested in a dispatched worker's, T-464): a review fail's REPRO can't rerun")
    def test_fix_round_hit_parks_at_that_round(self):
        cfg = self.root / ".ergon.toml"
        cfg.write_text('review = ["sonnet"]\nverify = "true"\n' + cfg.read_text())
        self.limit_at(3600)
        self.env.update(FAKE_STOPS="ok|limit|ok", FAKE_REVIEWS="REPRO: false\nREVIEW: fail — name it better|REVIEW: pass")
        out = self.ergon("dispatch", "--max", "6").stdout
        self.assertEqual(self.status("T-001"), "blocked", out)
        self.assertTrue(self.mark().endswith(" fix 1"), self.mark())
        self.assertIn("review (opus) failed: name it better", self.rows("limited")[0]["fixing"])
        self.reset_passes()
        next_second()  # run logs are named to the second
        out = self.ergon("dispatch", "--max", "6").stdout
        self.assertEqual(self.status("T-001"), "done", out)
        calls = self.calls()
        self.assertEqual([(c["agent"], c["resume"]) for c in calls],
                         [("SONNET", None), ("REVIEW", None), ("SONNET", "s-1"), ("SONNET", "s-1"), ("REVIEW", None)])
        self.assertIn("during review fix round 1", calls[3]["prompt"])

    def test_restart_keeps_the_verify_fix_rounds_used(self):  # T-527
        """The limit stops verify fix round 2 of 2: after the reset that round runs as the resumed
        one, then the task blocks with no round left: 4 worker calls, not 6."""
        cfg = self.root / ".ergon.toml"
        cfg.write_text('verify = "false"\nverify_rounds = 2\n' + cfg.read_text())
        self.limit_at(3600)
        self.env["FAKE_STOPS"] = "ok|ok|limit|ok"
        self.ergon("dispatch", "--max", "6")
        self.assertTrue(self.mark().endswith(" verify 2"), self.mark())
        self.reset_passes()
        next_second()  # run logs are named to the second
        out = self.ergon("dispatch", "--max", "6").stdout
        self.assertEqual(self.status("T-001"), "blocked", out)
        self.assertIn("no verify fix rounds left (verify_rounds = 2)", self.text())
        self.assertEqual(len(self.calls()), 4, [c["agent"] for c in self.calls()])

    @unittest.skipUnless(has_repro_sandbox(), "no REPRO sandbox here (none installed, or nested in a dispatched worker's, T-464): a review fail's REPRO can't rerun")
    def test_restart_keeps_the_review_fix_rounds_used(self):  # T-527
        """The limit stops review fix round 1 of 1: after the reset that round is the resumed
        one, and a second veto blocks with no fix round left."""
        cfg = self.root / ".ergon.toml"
        cfg.write_text('review = ["sonnet"]\nverify = "true"\nreview_rounds = 1\n' + cfg.read_text())
        self.limit_at(3600)
        self.env.update(FAKE_STOPS="ok|limit|ok", FAKE_REVIEWS="REPRO: false\nREVIEW: fail — name it better")
        self.ergon("dispatch", "--max", "6")
        self.assertTrue(self.mark().endswith(" fix 1"), self.mark())
        self.reset_passes()
        next_second()
        out = self.ergon("dispatch", "--max", "6").stdout
        self.assertEqual(self.status("T-001"), "blocked", out)
        self.assertIn("no fix rounds left (review_rounds = 1)", self.text())
        self.assertEqual([c["agent"] for c in self.calls()], ["SONNET", "REVIEW", "SONNET", "SONNET", "REVIEW"])

    def test_only_dispatch_writes_the_mark(self):
        self.limit_at(3600)
        self.env["FAKE_STOPS"] = "limit"
        self.ergon("dispatch", "--max", "6")
        mark = self.mark()
        f = str(self.task_file("T-001"))
        self.assertIn("dispatch only", self.guard("Edit", {"file_path": f, "old_string": f"limited: {mark}\n",
                                                           "new_string": ""}))
        self.assertIn("dispatch only", self.guard("Edit", {"file_path": f, "old_string": f"limited: {mark}",
                                                           "new_string": "limited: 2026-01-01T00:00:00Z worker"}))
        self.assertIn("dispatch only", self.ergon("set", "T-001", "limited=x", check=False).stderr)
        # a worker must not un-park itself (T-379): inside an agent shell set refuses, naming the human escape
        for st in ("ready", "doing"):
            r = self.ergon("set", "T-001", f"status={st}", check=False, env=dict(self.env, CLAUDECODE="1"))
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("parked by the usage limit", r.stderr)
            self.assertIn("a human's `ergon set T-001 status=ready`, run in their own terminal, un-parks it now",
                          r.stderr)
        self.assertEqual(self.status("T-001"), "blocked")
        self.assertEqual(self.mark(), mark)
        # a mark on a task that isn't blocked fails check
        text = self.text()
        self.task_file("T-001").write_text(text.replace("status: blocked", "status: ready"))
        r = self.ergon("check", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("limited: is set but status is ready", r.stdout + r.stderr)
        self.task_file("T-001").write_text(text)
        self.ergon("check")
        code, out = test_dispatch.TestAccept.human(self, "close", "T-001", "--as", "dropped", "--reason", "re-plan")
        self.assertEqual(code, 0, out)
        self.assertIsNone(self.mark())
        self.ergon("check")

    def test_a_humans_set_unparks_a_limited_task(self):  # T-379
        self.limit_at(3600)
        self.env["FAKE_STOPS"] = "limit"
        self.ergon("dispatch", "--max", "6")
        mark = self.mark()
        self.assertTrue(mark)
        self.assertIn("dispatch only", self.ergon("set", "T-001", "limited=x", check=False).stderr)
        self.assertIn("dispatch only", self.ergon("set", "T-001", "status=ready", "limited=x", check=False).stderr)
        self.assertEqual((self.status("T-001"), self.mark()), ("blocked", mark))
        r = self.ergon("set", "T-001", "status=ready")  # outside an agent shell: a human
        self.assertIn(f"T-001: un-parked from the usage limit (dropped `limited: {mark}`); now ready", r.stdout)
        self.assertEqual(self.status("T-001"), "ready")
        self.assertIsNone(self.mark())
        notes = self.text().partition("## Notes")[2]
        self.assertIn(f"un-parked from the usage limit (`limited: {mark}`), now ready", notes)
        row = self.rows("status")[-1]
        self.assertEqual((row["from"], row["to"], row["agent"]), ("blocked", "ready", False))
        self.ergon("check")

    def test_unpark_needs_no_epic_checkout(self):  # T-379
        self.ergon("new", "epic", "Big thing")
        approve_epic(self)
        self.ergon("new", "task", "Part", "--tier", "sonnet", "--epic", "E-001")
        f = self.task_file("T-002")
        stamp(f)
        f.write_text(re.sub(r"(?m)^status: \w+$", "status: blocked\nlimited: 2099-01-01T00:00:00Z worker",
                            f.read_text(), count=1))
        self.assertEqual(self.mark("T-002"), "2099-01-01T00:00:00Z worker")
        r = self.ergon("set", "T-002", "status=doing")  # from the main checkout, no `ergon start E-001`
        self.assertIn("un-parked", r.stdout)
        self.assertEqual((self.status("T-002"), self.mark("T-002")), ("doing", None))
        self.assertFalse((self.root / ".claude" / "worktrees" / "E-001").exists())
        self.ergon("check")


class TestResetTimeClock(unittest.TestCase):
    """T-530: a reset named by clock time alone, read across midnight or a DST change (Europe/Lisbon)."""

    def setUp(self):
        import os
        from zoneinfo import ZoneInfo
        from ergon import limits
        self.limits = limits
        self.lisbon = ZoneInfo("Europe/Lisbon")
        old = os.environ.get("TZ")
        os.environ["TZ"] = "Europe/Lisbon"
        time.tzset()

        def restore():
            if old is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old
            time.tzset()
        self.addCleanup(restore)

    def at(self, *when):
        return datetime.datetime(*when, tzinfo=self.lisbon).timestamp()

    def rt(self, text, now):
        return self.limits.reset_time(text, now)

    def test_across_midnight_is_40_minutes_ago(self):
        now = self.at(2026, 11, 19, 0, 10)
        for text in ("resets 11:30pm", "resets 11:30pm (Europe/Lisbon)"):
            self.assertEqual(self.rt(text, now), self.at(2026, 11, 18, 23, 30))

    def test_same_day_is_40_minutes_ago(self):
        now = self.at(2026, 11, 18, 22, 10)
        self.assertEqual(self.rt("resets 9:30pm", now), self.at(2026, 11, 18, 21, 30))

    def test_past_the_hour_slack_is_tomorrow(self):
        now = self.at(2026, 11, 18, 22, 40)
        self.assertEqual(self.rt("resets 9:30pm", now), self.at(2026, 11, 19, 21, 30))

    def test_spring_change_with_and_without_zone(self):
        now = self.at(2026, 3, 28, 23, 30)
        want = self.at(2026, 3, 29, 3, 0)
        self.assertEqual(self.rt("resets 3am", now), want)
        self.assertEqual(self.rt("resets 3am (Europe/Lisbon)", now), want)

    def test_autumn_change_without_zone(self):
        now = self.at(2026, 10, 24, 23, 30)
        want = self.at(2026, 10, 25, 9, 0)
        self.assertEqual(self.rt("resets 9am", now), want)
        self.assertEqual(self.rt("resets 9am (Europe/Lisbon)", now), want)

    def test_month_and_day_unchanged(self):
        now = self.at(2026, 11, 18, 12, 0)
        self.assertEqual(self.rt("resets Nov 21, 3pm (Europe/Lisbon)", now), self.at(2026, 11, 21, 15, 0))
