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

    def keep_config(self):
        """Put the config module back after the test, so a cap it read doesn't reach another test."""
        from unittest.mock import patch
        from ergon import config as C
        kept = patch.dict(vars(C))
        kept.start()
        self.addCleanup(kept.stop)

    def test_budget_cap_reads(self):
        from ergon import config as C
        self.assertEqual(C.budget_cap("20%"), 20)
        self.assertEqual(C.budget_cap("12.5%"), 12.5)
        self.assertEqual(C.budget_cap(None), 20)
        self.assertEqual(C.budget_cap("off"), C.CAP_OFF)
        for bad in (20, 0, -1, True, False, "20", "$20", "120%", "0%", "20%/7d", "abc", "", "inf%", "none"):
            with self.assertRaises(C.NotConfigured, msg=bad):
                C.budget_cap(bad)
        self.cfg('budget_cap = "lots"')
        r = self.ergon("dispatch", "--dry-run", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("explicit percentage", r.stdout + r.stderr)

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

    def test_rolling_default_persists_across_dispatches(self):
        self.tasks(2)
        self.env.update(FAKE_FIVE_HOUR="0.1|0.1|0.3", FAKE_PROBES=str(Path(self.tmp.name) / "probes"))
        self.ergon("dispatch", "--max", "1")
        self.assertEqual(self.statuses(2), ["done", "ready"])
        calls = [r for r in history(self.root) if r["event"] == "window_call" and "ended" in r]
        self.assertEqual(calls[0]["points"], {"5h": 20, "7d": 0})
        out = self.ergon("dispatch").stdout
        self.assertIn("budget_cap 20% per window", out)
        self.assertEqual(self.statuses(2), ["done", "ready"])

    def test_configured_weekly_cap_ages_independently(self):
        from ergon import budget, config
        from unittest.mock import patch
        now = time.time()
        rows = [{"event": "window_call", "provider": "claude", "call": "a",
                 "ended": now - 6 * 3600, "points": {"5h": 15, "7d": 12}}]
        with patch.object(config, "BUDGET_CAP", 12):
            state = budget.cap_state(rows=rows, now=now)
            self.assertEqual(state["windows"]["5h"]["left"], 12)
            self.assertFalse(state["ok"])
            self.assertTrue(budget.cap_state("codex", rows=rows, now=now)["ok"])
            self.assertTrue(budget.cap_state(rows=rows, now=now + 7 * 86400)["ok"])

    def test_refuses_missing_either_window_and_disabled_probes(self):
        self.tasks(1)
        for key in ("FAKE_FIVE_HOUR", "FAKE_SEVEN_DAY"):
            with self.subTest(key=key):
                self.env[key] = ""
                result = self.ergon("dispatch", check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("no verified usage window", result.stderr)
                self.assertEqual(self.status("T-001"), "ready")
                del self.env[key]
        self.cfg("limit_probe = false")
        self.assertIn("no verified usage window", self.ergon("dispatch", check=False).stderr)

    def test_numeric_dollar_settings_need_migration(self):
        self.tasks(1)
        for flag in ("--budget", "--budget-total"):
            result = self.ergon("dispatch", flag, "5", check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("explicit percentage", result.stderr)
        self.cfg("budget_call = 5")
        self.assertIn("explicit percentage", self.ergon("dispatch", check=False).stderr)

    def test_running_calls_reserve_before_launch_and_reconcile_before_release(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        from unittest.mock import patch
        from ergon import budget, config, runner
        before = {name: {"used": 10, "reset": time.time() + span} for name, span in budget.SPANS.items()}
        after = {name: dict(win, used=30) for name, win in before.items()}
        running, release, second = Event(), Event(), Event()

        def first():
            with budget.reserve("claude", None, 60):
                running.set()
                self.assertTrue(release.wait(5))

        def next_call():
            second.set()
            with self.assertRaises(budget.Refused):
                with budget.reserve("claude", None, 60):
                    self.fail("second call started past the cap")

        with patch.object(config, "RUNS", self.hist.parent, create=True), patch.object(config, "BUDGET_CAP", 20), \
                patch.object(runner, "usage_windows", side_effect=[before, after]), ThreadPoolExecutor(2) as pool:
            one = pool.submit(first)
            self.assertTrue(running.wait(5))
            self.assertFalse(budget.cap_state()["ok"])
            two = pool.submit(next_call)
            self.assertTrue(second.wait(5))
            self.assertFalse(two.done())
            release.set()
            one.result(5)
            two.result(5)
            self.assertFalse(budget.cap_state()["ok"])

    def test_missing_after_or_reset_charges_conservatively(self):
        from ergon import budget
        before = {name: {"used": 10, "reset": 100} for name in budget.SPANS}
        after = {"5h": {"used": 2, "reset": 200}}
        self.assertEqual(budget.consumption(before, after), {"5h": 100, "7d": 100})

    def test_reset_jitter_within_one_window_charges_what_was_used(self):
        # Codex 0.178.0 rollouts carry resets_at 1797969576, ...577 and ...578 in one 7d window.
        from ergon import budget
        before = {"5h": {"used": 2.0, "reset": 1797382777}, "7d": {"used": 10.0, "reset": 1797969576}}
        after = {"5h": {"used": 3.0, "reset": 1797382776}, "7d": {"used": 11.0, "reset": 1797969578}}
        self.assertEqual(budget.consumption(before, after), {"5h": 1.0, "7d": 1.0})
        moved = {"5h": {"used": 3.0, "reset": 1797382777 + budget.RESET_JITTER + 1}, "7d": after["7d"]}
        self.assertEqual(budget.consumption(before, moved), {"5h": 100, "7d": 1.0})

    def test_call_that_starts_an_idle_window_pays_what_it_used(self):
        from ergon import budget
        span, now = budget.SPANS["5h"], 1_800_000_000
        before = {"5h": {"used": 0, "reset": now + span}}
        def after(used, shift):
            return {"5h": {"used": used, "reset": now + span + shift}}
        self.assertEqual(budget.consumption(before, after(3, 90), now), {"5h": 3})
        self.assertEqual(budget.consumption(before, after(0, 90), now), {"5h": 0})
        self.assertEqual(budget.consumption(before, after(3, span), now), {"5h": 100})
        self.assertEqual(budget.consumption(before, after(3, span + 5), now), {"5h": 100})
        self.assertEqual(budget.consumption(before, after(3, 90)), {"5h": 100})

    def test_idle_window_exception_needs_idle_reading_one_span_ahead(self):
        from ergon import budget
        span, now = budget.SPANS["5h"], 1_800_000_000
        after = {"5h": {"used": 5, "reset": now + span + 90}}
        busy = {"5h": {"used": 1, "reset": now + span}}
        self.assertEqual(budget.consumption(busy, after, now), {"5h": 100})
        far = {"5h": {"used": 0, "reset": now + span // 2}}
        self.assertEqual(budget.consumption(far, after, now), {"5h": 100})

    def test_restart_counts_unfinished_reservation_and_refuses_low_headroom(self):
        from unittest.mock import patch
        from ergon import budget, config, runner
        from ergon import history as H
        now = time.time()
        with patch.object(config, "RUNS", self.hist.parent, create=True), patch.object(config, "BUDGET_CAP", 20):
            H.record("window_call", call="lost", provider="codex", deadline=now + 60,
                     points={"5h": 20, "7d": 20})
            with patch.object(runner, "usage_windows") as read:
                with self.assertRaises(budget.Refused), budget.reserve("codex", None, 60):
                    self.fail("a crashed call's reservation must count")
                read.assert_not_called()
            snapshot = {name: {"used": 99.5, "reset": now + span} for name, span in budget.SPANS.items()}
            with patch.object(runner, "usage_windows", return_value=snapshot):
                with self.assertRaisesRegex(budget.Refused, "less than one point"), budget.reserve("claude", None, 60):
                    self.fail("the provider has insufficient verified headroom")

    def test_cap_off_passes_a_spent_cap_and_a_percentage_refuses(self):
        from unittest.mock import patch
        from ergon import budget, config, runner
        from ergon import history as H
        C, now = config, time.time()
        wins = {name: {"used": 50, "reset": now + span} for name, span in budget.SPANS.items()}
        with patch.object(C, "RUNS", self.hist.parent, create=True), patch.object(C, "BUDGET_ERROR", None), \
                patch.object(C, "CFG", {"budget_cap": "off"}, create=True), \
                patch.object(runner, "usage_windows", return_value=wins):
            H.record("window_call", call="old", ended=now, provider="claude", points={"5h": 90, "7d": 90})
            with patch.object(C, "BUDGET_CAP", C.CAP_OFF):
                with budget.reserve("claude", None, 60):
                    st = budget.cap_state()
                    self.assertEqual((st["off"], st["ok"], st["left"], st["frees"]), (True, True, C.CAP_OFF, None))
                    self.assertEqual(st["windows"]["5h"]["held"], C.CAP_OFF)  # a Codex call's share: no mid-call stop
                    budget.verify("claude", wins, st)
                self.assertEqual(budget.cap_line(budget.cap_state()),
                                 "budget_cap off (claude, rolling): 5h spent 90.0%, 7d spent 90.0%")
                with self.assertRaises(budget.Refused), budget.reserve("claude", 20.0, 60):
                    self.fail("a percentage on the call wins over off")
                with self.assertRaisesRegex(budget.Refused, "no verified usage window"):
                    budget.verify("claude", None, budget.cap_state())
                full = {name: dict(w, used=99.5) for name, w in wins.items()}
                with self.assertRaisesRegex(budget.Refused, "less than one point"):
                    budget.verify("claude", full, budget.cap_state())
            with patch.object(C, "BUDGET_CAP", 20.0):
                self.assertFalse(budget.cap_state(budget=C.CAP_OFF)["off"])  # --budget off keeps the file's cap
                with self.assertRaisesRegex(budget.Refused, "budget_cap 20%"), budget.reserve("claude", None, 60):
                    self.fail("a spent percentage cap must refuse")
        self.assertNotIn("Infinity", self.hist.read_text())

    def test_reserve_parallel_only_with_cap_off(self):
        import threading
        from unittest.mock import patch
        from ergon import budget, config, runner

        now = time.time()
        wins = {name: {"used": 10, "reset": now + span} for name, span in budget.SPANS.items()}
        with patch.object(config, "RUNS", self.hist.parent, create=True), patch.object(config, "BUDGET_ERROR", None), \
                patch.object(config, "CFG", {"budget_cap": "off"}, create=True), \
                patch.object(runner, "usage_windows", return_value=wins):
            for cap, overlaps in ((config.CAP_OFF, True), (20, False)):
                with self.subTest(cap=cap), patch.object(config, "BUDGET_CAP", cap):
                    entered, release, started = threading.Event(), threading.Event(), threading.Event()
                    errors = []

                    def second():
                        started.set()
                        try:
                            with budget.reserve("claude", None, 60):
                                entered.set()
                                release.wait(5)
                        except Exception as exc:
                            errors.append(exc)

                    with budget.reserve("claude", None, 60):
                        thread = threading.Thread(target=second)
                        thread.start()
                        self.assertTrue(started.wait(2))
                        self.assertEqual(entered.wait(0.5), overlaps)
                        release.set()
                    thread.join(5)
                    self.assertFalse(thread.is_alive())
                    self.assertFalse(errors)
                    self.assertTrue(entered.is_set())

    def test_cap_off_dispatches_past_spent_points(self):
        self.tasks(1)
        self.cfg('budget_cap = "off"')
        self.rows((0, "window_call", {"provider": "claude", "call": "old", "ended": time.time(),
                                      "points": {"5h": 90, "7d": 90}}))
        out = self.ergon("dispatch").stdout
        self.assertIn("budget_cap off (claude, rolling): 5h spent 90.0%", out)
        self.assertEqual(self.status("T-001"), "done")
        status = (self.hist.parent / "dispatch" / "status.json").read_text()
        self.assertNotIn("Infinity", status)  # not JSON
        rec = json.loads(status)
        self.assertEqual((rec["cap_left"], rec["cap_points"]), (None, "off"))

    def test_cap_off_reaches_the_standing_loop_and_the_board(self):
        from unittest.mock import patch
        from ergon import budget, config as C, status, tasks as T
        self.cfg('budget_cap = "off"')
        (self.root / ".ergon.toml").write_text((self.root / ".ergon.toml").read_text() + '\n[standing]\nbudget = "off"\n')
        self.keep_config()
        C.configure(self.root)
        self.assertIsNone(C.BUDGET_ERROR)
        self.assertEqual((C.BUDGET_CAP, C.STANDING["budget"]), (C.CAP_OFF, C.CAP_OFF))
        # standing.py hands the loop cap_text() as --budget: it must read back as the same cap
        self.assertEqual([C.budget_cap(budget.cap_text(v)) for v in (C.CAP_OFF, 12.5)], [C.CAP_OFF, 12.5])
        for rec in ({"state": "running", "cap_points": "off"}, {"state": "stopped"}):
            with patch.object(status, "dispatch_status", return_value=rec):
                v = T.dispatch_view()
            json.dumps(v, allow_nan=False)
            self.assertIsNone(v["left"])
            self.assertIn("budget_cap off", v["spend_line"])

    def test_a_bad_cap_sets_the_error_and_stops_calls_even_with_budget_off(self):
        from unittest.mock import patch
        from ergon import budget, config as C
        self.tasks(1)
        self.cfg('budget_cap = "of"')
        self.keep_config()
        C.configure(self.root)
        self.assertIn("explicit percentage", C.BUDGET_ERROR)
        with patch.object(budget._runner, "usage_windows") as read:
            for value in (None, C.CAP_OFF):
                with self.assertRaisesRegex(budget.Refused, "explicit percentage"), budget.reserve("claude", value, 60):
                    self.fail("a bad budget_cap must stop calls")
            read.assert_not_called()
        self.assertNotEqual(self.ergon("dispatch", "--budget", "off", check=False).returncode, 0)
        self.assertEqual(self.status("T-001"), "ready")


class TestTaskUsage(DispatchProject):
    """T-820: each window_call row names its task or epic, its kind and its model. budget.usage()
    sums the rows by task, provider and model, and `ergon show` prints the sums."""
    config = DispatchProject.config.replace('worker_rules = "WORKER.md"', 'worker_rules = "WORKER.md"\n'
                                            '        verify = "test $(wc -l < T-001.txt) -ge 2"\n'
                                            '        review = ["haiku"]')

    def setUp(self):
        super().setUp()
        self.hist = self.root / "tasks" / "runs" / "history.jsonl"

    def call(self, call, task, kind, provider, model, at, points, **extra):
        return {"at": "2026-12-21T10:00:00+00:00", "task": task, "epic": None, "event": "window_call",
                "call": call, "provider": provider, "kind": kind, "model": model, "started": at,
                "ended": at + 60, "points": points, "unmeasured": [], **extra}

    def test_worker_fix_round_and_review_rows_name_the_task(self):
        self.ergon("new", "task", "Measured", "--tier", "haiku")
        self.ergon("new", "task", "Never run", "--tier", "haiku")
        stamp(self.task_file("T-001"))
        out = self.ergon("dispatch", "--max", "1").stdout
        self.assertEqual(self.status("T-001"), "done", out)
        ended = [r for r in history(self.root) if r["event"] == "window_call" and "ended" in r]
        self.assertEqual([(r["task"], r["kind"], r["provider"], r["model"]) for r in ended],
                         [("T-001", "worker", "claude", "claude-haiku-5-5"), ("T-001", "fix", "claude", "claude-haiku-5-5"),
                          ("T-001", "review", "claude", "claude-sonnet-5-5")])
        self.assertEqual([r["unmeasured"] for r in ended], [[], [], []])
        show = self.ergon("show", "T-001").stdout
        # the fake probe reads the same 10% each time: 0 points, which is "<1%", not free
        self.assertIn("usage  claude: <1% of the 5-hour limit, <1% of the weekly limit\n"
                      "  claude-haiku-5-5: <1%, <1%\n  claude-sonnet-5-5: <1%, <1%\n", show)
        # a task from before T-820, next to rows that name no task
        with open(self.root / "tasks" / "runs" / "history.jsonl", "a") as f:
            f.write(json.dumps({"at": "2026-12-01T10:00:00+00:00", "task": None, "epic": None, "event": "window_call",
                                "call": "old", "provider": "claude", "ended": 1, "points": {"5h": 3, "7d": 1},
                                "before": {"5h": {"used": 1, "reset": 9}}}) + "\n")
        self.assertIn("usage  not measured\n", self.ergon("show", "T-002").stdout)

    def test_sums_by_provider_and_model(self):
        from ergon import budget
        rows = [self.call("w", "T-001", "worker", "codex", "gpt-6.1-terra", 100, {"5h": 7, "7d": 1}),
                self.call("f", "T-001", "fix", "codex", "gpt-6.1-terra", 200, {"5h": 2, "7d": 1}),
                self.call("r", "T-001", "review", "codex", "gpt-6-luna", 300, {"5h": 2, "7d": 0}),
                self.call("d", "T-001", "diagnose", "claude", "claude-opus-5-5", 400, {"5h": 3.5, "7d": 0.25}),
                self.call("p", None, "prep", "codex", "gpt-6.1-terra", 500, {"5h": 5, "7d": 5}),  # several tasks: never split
                self.call("o", "T-002", "worker", "codex", "gpt-6-luna", 600, {"5h": 4, "7d": 1}),
                {"event": "window_call", "call": "old", "provider": "claude", "ended": 1, "points": {"5h": 9, "7d": 9},
                 "before": {"5h": {"used": 1, "reset": 9}, "7d": {"used": 1, "reset": 9}},
                 "after": {"5h": {"used": 10, "reset": 9}, "7d": {"used": 10, "reset": 9}}}]  # from before T-820
        sums = budget.usage(rows)
        codex, claude = sums["T-001"]["codex"], sums["T-001"]["claude"]
        self.assertEqual((codex["calls"], codex["5h"]["points"], codex["7d"]["points"]), (3, 11, 2))
        self.assertEqual({m: (b["5h"]["points"], b["7d"]["points"]) for m, b in codex["models"].items()},
                         {"gpt-6.1-terra": (9, 2), "gpt-6-luna": (2, 0)})
        self.assertEqual((claude["5h"]["points"], claude["7d"]["points"]), (3.5, 0.25))
        self.assertEqual(set(sums), {"T-001", "T-002", None})
        self.assertEqual((sums[None]["codex"]["5h"]["points"], sums[None]["claude"]["5h"]["points"]), (5, 9))
        self.assertEqual(budget.usage_lines(sums["T-001"]), [
            "usage  claude: 4% of the 5-hour limit, <1% of the weekly limit",
            "  claude-opus-5-5: 4%, <1%",
            "usage  codex: 11% of the 5-hour limit, 2% of the weekly limit",
            "  gpt-6-luna: 2%, <1%",
            "  gpt-6.1-terra: 9%, 2%"])
        self.assertEqual(budget.usage_lines(None), ["usage  not measured"])
        # a task can run across several 5-hour windows, so its sum can pass 100%
        more = [self.call(str(n), "T-003", "worker", "codex", "gpt-6-luna", 1000 * n, {"5h": 60, "7d": 6}) for n in (1, 2)]
        self.assertEqual(budget.usage_lines(budget.usage(more)["T-003"])[0],
                         "usage  codex: 120% of the 5-hour limit, 12% of the weekly limit")

    def test_a_reset_window_is_unmeasured_but_the_cap_counts_100(self):
        from unittest.mock import patch
        from ergon import budget, config, runner
        now = time.time()
        before = {name: {"used": 10, "reset": now + span} for name, span in budget.SPANS.items()}
        after = {"5h": {"used": 2, "reset": now + 5 * 3600 + 3600}, "7d": dict(before["7d"], used=12)}
        with patch.object(config, "RUNS", self.hist.parent, create=True), patch.object(config, "BUDGET_CAP", 20), \
                patch.object(runner, "usage_windows", side_effect=[before, after]):
            with budget.tag("worker", {"id": "T-001"}), budget.reserve("claude", None, 60, model="opus"):
                pass
            ended = [r for r in history(self.root) if r["event"] == "window_call" and "ended" in r]
            self.assertEqual([(r["task"], r["kind"], r["model"], r["points"], r["unmeasured"]) for r in ended],
                             [("T-001", "worker", "claude-opus-5-5", {"5h": 100, "7d": 2}, ["5h"])])
            st = budget.cap_state()
            self.assertEqual((st["windows"]["5h"]["spent"], st["ok"]), (100, False))  # the cap counts the worst case
        sums = budget.usage(history(self.root))["T-001"]
        self.assertEqual([sums["claude"]["5h"][k] for k in ("points", "measured", "unmeasured")], [0, 0, 1])
        self.assertEqual(budget.usage_lines(sums), [
            "usage  claude: the 5-hour limit not measured, 2% of the weekly limit",
            "  claude-opus-5-5: not measured, 2%"])
        mixed = budget.usage([self.call("a", "T-001", "worker", "claude", "opus", 100, {"5h": 100, "7d": 1}, unmeasured=["5h"]),
                              self.call("b", "T-001", "fix", "claude", "opus", 200, {"5h": 3, "7d": 1})])
        self.assertEqual(budget.usage_lines(mixed["T-001"])[0],
                         "usage  claude: 3% of the 5-hour limit (1 call not measured), 2% of the weekly limit")

    def test_overlapping_calls_are_shared_whichever_ends_first(self):
        import threading
        from unittest.mock import patch
        from ergon import budget, config, runner
        now = time.time()
        wins = {name: {"used": 10, "reset": now + span} for name, span in budget.SPANS.items()}
        with patch.object(config, "RUNS", self.hist.parent, create=True), patch.object(config, "BUDGET_ERROR", None), \
                patch.object(config, "CFG", {"budget_cap": "off"}, create=True), \
                patch.object(config, "BUDGET_CAP", config.CAP_OFF), patch.object(runner, "usage_windows", return_value=wins):
            entered, release = threading.Event(), threading.Event()

            def second():
                with budget.tag("worker", {"id": "T-002"}), budget.reserve("claude", None, 60, model="opus"):
                    entered.set()
                    release.wait(5)

            with budget.tag("worker", {"id": "T-001"}), budget.reserve("claude", None, 60, model="opus"):
                thread = threading.Thread(target=second)
                thread.start()
                self.assertTrue(entered.wait(5))
            # T-001's call ended first, while T-002's still runs: it is shared already
            self.assertEqual(budget.usage()["T-001"]["claude"]["shared"], 1)
            release.set()
            thread.join(5)
            with budget.tag("review", {"id": "T-003"}), budget.reserve("claude", None, 60, model="opus"):
                pass
        sums = budget.usage(history(self.root))
        self.assertEqual([sums[t]["claude"]["shared"] for t in ("T-001", "T-002", "T-003")], [1, 1, 0])
        self.assertEqual(budget.usage_lines(sums["T-002"])[-1], "  1 of 1 call overlapped other calls, so their points are shared")


class TestShares(unittest.TestCase):
    """T-821: one format, `5h 11%, 7d 2%`, for every display of what calls took from the limits.
    Pure: the rows and the rate are passed in, so nothing reads the history."""
    PER = {"5h": 8.0, "7d": 4.0}  # points per dollar of an older dispatch's measurement

    @staticmethod
    def call(task, kind, points, model="claude-sonnet-5-5", provider="claude", started=1000, pid=1, epic=None):
        base = {"at": "2026-12-21T10:00:00+00:00", "task": task, "epic": epic, "event": "window_call",
                "call": f"{task}-{kind}-{started}", "provider": provider, "kind": kind, "model": model, "started": started}
        return [dict(base, pid=pid, deadline=started + 600, points={}),
                dict(base, ended=started + 60, points=points, unmeasured=[])]

    @staticmethod
    def end(task, event="worker_end", **kw):
        return {"at": "2026-12-21T10:00:00+00:00", "task": task, "epic": None, "event": event, **kw}

    def test_a_measured_call_an_older_claude_row_and_an_older_codex_row(self):
        from ergon import limits
        rows = [self.end("T-1", cost=0.5),  # older Claude: only its dollar cost
                self.end("T-1", cli="codex"),  # older Codex: no cost at all
                *self.call("T-1", "worker", {"5h": 4, "7d": 1}, model="claude-opus-5-5"),
                self.end("T-1", cost=0.3)]  # owns the call above: its cost is not added again
        owned = limits.split(rows)[2]
        self.assertEqual([limits.text(limits.row_use(r, owned, self.PER)) for r in rows if r["event"] == "worker_end"],
                         ["5h ≈4%, 7d ≈2%", "not measured", "5h 4%, 7d 1%"])
        use = limits.use(rows, self.PER)
        self.assertEqual(limits.text(use), "claude 5h ≈8%, 7d ≈3%; codex not measured")
        self.assertEqual(limits.lines(use), ["claude 5h ≈8%, 7d ≈3%", "  claude-opus-5-5 5h 4%, 7d 1%",
                                             "  unknown 5h ≈4%, 7d ≈2%", "codex not measured", "  unknown not measured"])

    def test_never_zero_percent_and_never_dollars(self):
        from ergon import limits
        self.assertEqual(limits.text({}), "not measured")
        self.assertEqual(limits.text(limits.estimate(0.5, "claude", None, {"5h": None, "7d": None})), "not measured")
        self.assertEqual(limits.text(limits.estimate(0.5, "claude", None, {"5h": 8.0, "7d": None})),
                         "5h ≈4%, 7d not measured")
        self.assertEqual(limits.text(limits.estimate(0, "claude", None, self.PER)), "not measured")
        self.assertEqual(limits.text(limits.estimate(0.5, "codex", None, self.PER)), "not measured")
        # Codex reports whole points: a measured call can read 0, which is "<1%", not free
        self.assertEqual(limits.text(limits.use(self.call("T-1", "worker", {"5h": 0, "7d": 0}))), "5h <1%, 7d <1%")

    def test_a_total_over_two_providers_keeps_one_pair_each(self):
        from ergon import limits
        rows = [*self.call("T-1", "worker", {"5h": 30, "7d": 5}, started=1000),
                *self.call("T-1", "review", {"5h": 7, "7d": 1}, model="gpt-6.1-terra", provider="codex", started=2000)]
        use = limits.use(rows)
        self.assertEqual(limits.text(use), "claude 5h 30%, 7d 5%; codex 5h 7%, 7d 1%")  # never 37%

    def test_two_models_of_one_provider(self):
        from ergon import limits
        rows = [*self.call("T-1", "worker", {"5h": 4, "7d": 1}, model="claude-opus-5-5", started=1000),
                *self.call("T-1", "fix", {"5h": 2, "7d": 1}, model="claude-haiku-5-5", started=2000)]
        self.assertEqual(limits.lines(limits.use(rows), "  "),
                         ["  claude 5h 6%, 7d 2%", "    claude-haiku-5-5 5h 2%, 7d 1%",
                          "    claude-opus-5-5 5h 4%, 7d 1%"])
        self.assertEqual(limits.text(limits.add(limits.use(rows), factor=1 / 2)), "5h 3%, 7d 1%")  # a mean of two runs

    def test_since_reads_this_process_calls_by_kind_and_item(self):
        from ergon import limits
        rows = [*self.call("T-1", "worker", {"5h": 4, "7d": 1}, started=1000, pid=7),
                *self.call("T-2", "diagnose", {"5h": 2, "7d": 1}, started=1100, pid=7),
                *self.call("T-1", "worker", {"5h": 9, "7d": 9}, started=1200, pid=8),  # another process
                *self.call("T-1", "worker", {"5h": 9, "7d": 9}, started=900, pid=7)]  # before t0
        self.assertEqual(limits.text(limits.since(1000, pid=7, rows=rows)), "5h 6%, 7d 2%")
        self.assertEqual(limits.text(limits.since(1000, kinds=("diagnose",), pid=7, rows=rows)), "5h 2%, 7d 1%")
        self.assertEqual(limits.text(limits.since(1000, item="T-1", pid=7, rows=rows)), "5h 4%, 7d 1%")

    def test_every_row_with_a_cost_owns_the_calls_of_its_kind(self):
        """limits.OWNS names the call kinds each SPEND_EVENTS row owns; tasks.CALL_KINDS and
        tasks.SPEND_KINDS put a row and its calls under the same status kind."""
        from ergon import history, limits, tasks
        self.assertEqual(set(limits.OWNS), set(history.SPEND_EVENTS))
        for event, kinds in limits.OWNS.items():
            for kind in kinds:
                self.assertEqual(tasks.CALL_KINDS[kind], tasks.SPEND_KINDS[event], (event, kind))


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
        self.assertTrue(self.limits.unreachable_text(f"review (hard) failed: reviewer errored (success): {self.ENOTFOUND}"))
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
        self.assertEqual([(r["resets_at"], r["step"], r["session"], r["tier"]) for r in lim], [(at, "worker", "s-1", "medium")])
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
        self.assertEqual([(c["agent"], c["resume"]) for c in calls], [("MEDIUM", None), ("MEDIUM", "s-1")])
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
        self.assertEqual([(c["agent"], c["resume"]) for c in calls], [("MEDIUM", None), ("MEDIUM", "s-1")])
        self.assertIn("The usage limit stopped your work on T-001 during its run", calls[1]["prompt"])
        self.assertEqual([(r["after"], r["step"]) for r in self.rows("dispatched") if r.get("after")],
                         [("limit", "worker")])
        self.assertEqual([(r["after"], r["session"]) for r in self.rows("resumed")], [("limit", "s-1")])
        self.ergon("check")

    def test_probes_off_keeps_the_plain_wait(self):
        """T-266: `limit_probe = false` leaves no way to re-check, so the wait is the mark's."""
        cfg = self.root / ".ergon.toml"
        probes = Path(self.tmp.name) / "probes"
        self.env["FAKE_PROBES"] = str(probes)
        at = self.limit_at(3600)
        self.env["FAKE_STOPS"] = "limit|ok"
        self.ergon("dispatch", "--max", "6")
        self.assertEqual(self.status("T-001"), "blocked")
        cfg.write_text("limit_probe = false\n" + cfg.read_text())
        self.env.pop("FAKE_PROBE_LIMIT", None)
        probes.unlink(missing_ok=True)
        out = self.ergon("dispatch", "--max", "6").stdout
        self.assertIn(f"skipped  T-001  limited until {self.clock(at)}", out)
        self.assertEqual(self.status("T-001"), "blocked")
        self.assertFalse(probes.exists())

    def test_no_reset_in_the_message_waits_half_an_hour(self):
        self.env.update(FAKE_STOPS="limit", FAKE_LIMIT_TEXT="You've hit your limit",
                        FAKE_RESETS_0=str(int(time.time()) + 1800))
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
                              "--budget-total", "5%"], cwd=self.root, env=self.env, text=True,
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
                              "--budget-total", "5%"], cwd=self.root, env=self.env, text=True,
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
        self.assertEqual([c["agent"] for c in self.calls()], ["MEDIUM", "REVIEW", "REVIEW"])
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
        self.assertIn("review (hard) failed: name it better", self.rows("limited")[0]["fixing"])
        self.reset_passes()
        next_second()  # run logs are named to the second
        out = self.ergon("dispatch", "--max", "6").stdout
        self.assertEqual(self.status("T-001"), "done", out)
        calls = self.calls()
        self.assertEqual([(c["agent"], c["resume"]) for c in calls],
                         [("MEDIUM", None), ("REVIEW", None), ("MEDIUM", "s-1"), ("MEDIUM", "s-1"), ("REVIEW", None)])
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
        self.assertEqual([c["agent"] for c in self.calls()], ["MEDIUM", "REVIEW", "MEDIUM", "MEDIUM", "REVIEW"])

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

    def test_codex_try_again_at(self):  # T-771
        msg = "You've hit your usage limit. Upgrade to Pro, or try again at 12:51 PM."
        self.assertEqual(self.rt(msg, self.at(2026, 12, 18, 10, 35)), self.at(2026, 12, 18, 12, 51))
        self.assertEqual(self.rt("try again at 12:51 AM", self.at(2026, 12, 18, 23, 0)), self.at(2026, 12, 19, 0, 51))
        self.assertEqual(self.rt("try again at 14:05", self.at(2026, 12, 18, 10, 35)), self.at(2026, 12, 18, 14, 5))

    def test_codex_interruption_reads_the_time(self):
        from ergon import runner
        msg = "You've hit your usage limit. try again at 12:51 PM."
        got = runner.codex_interruption(msg)["limited"]["resets_at"]
        self.assertEqual(got, self.limits.reset_time(msg))
        self.assertIsNotNone(got)
        self.assertEqual(runner.codex_interruption(msg, retry_after=77)["limited"]["resets_at"], 77)
        self.assertIsNone(runner.codex_interruption("You've hit your usage limit.")["limited"]["resets_at"])

    def test_codex_without_a_time_uses_the_full_window(self):
        from ergon import runner
        orig = runner.usage_windows
        lim = {"cli": "codex", "resets_at": None}
        try:
            runner.usage_windows = lambda p: {"5h": {"used": 40, "reset": 2000}, "7d": {"used": 99.5, "reset": 5000}}
            self.assertEqual(self.limits.resets_at(lim, now=1000), 5000)
            runner.usage_windows = lambda p: {"5h": {"used": 40, "reset": 2000}}
            self.assertEqual(self.limits.resets_at(lim, now=1000), 1000 + 30 * 60)
            runner.usage_windows = lambda p: None
            self.assertEqual(self.limits.resets_at(lim, now=1000), 1000 + 30 * 60)
        finally:
            runner.usage_windows = orig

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
