"""Tests for `ergon prep` (split from test_ergon.py, T-436); shared fixtures live in test_ergon.py.

Run: python3 tests/run_parallel.py (in parallel), or python3 -m unittest discover -s tests
"""
import argparse
import contextlib
import io
import json
import os
import signal
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_ergon import ERGON, PrepProject, clean_env, fake_lookups, sh, skill_docs, stamp, window_call  # noqa: E402


class TestPrepFunctions(PrepProject):
    """T-326: fill, grade, tag, quiz, mock and arch as functions: each due() lists only what is
    stale, each run picks only that, returns {ran, wrote, cost, warning} and never raises on a
    failed claude call."""

    def test_prep_refuses_codex_steps_without_verified_windows(self):
        from unittest.mock import patch
        from ergon import config, prep, runner

        with patch.object(config, "PREP", ["fill", "grade", "restate"]), \
                patch.object(config, "TIER_SETTINGS", {"medium": {"cli": "codex"}, "easy": {"cli": "codex"}}), \
                patch.object(runner._codex_worker, "prepare", return_value=("codex", {})), \
                patch.object(runner, "usage_windows", return_value=None), \
                patch.object(runner._codex, "text") as helper, patch.object(runner, "run_proc") as proc:
            result, _ = self.quiet(prep.run, cap=1)
        self.assertEqual(len(result["warnings"]), 3)
        self.assertTrue(all("no verified usage window" in warning
                            for warning in result["warnings"]), result["warnings"])
        helper.assert_not_called()
        proc.assert_not_called()

    def test_grade_picks_only_stale_tasks(self):
        from ergon import grade as G
        self.assertEqual(G.due(), ["T-001", "T-002", "T-003", "T-004"])
        with self.patched():
            info, _ = self.quiet(G.run, "sonnet", 1.0)
        self.check_shape(info)
        self.assertEqual((sorted(info["wrote"]), info["cost"], info["warning"]),
                         (["T-001", "T-002", "T-003", "T-004"], 0.25, None))
        self.assertEqual(G.due(), [])
        with self.patched():  # nothing stale: no call at all
            info, _ = self.quiet(G.run)
        self.assertEqual((info["ran"], info["wrote"], info["cost"], len(self.calls)), ([], {}, 0, 1))
        self.edit("T-002")
        self.assertEqual(G.due(), ["T-002"])
        with self.patched():
            info, _ = self.quiet(G.run)
        self.assertEqual(list(info["wrote"]), ["T-002"])  # the anchors were asked about, not rewritten
        self.assertIn("T-002", info["ran"])

    def test_fill_picks_only_tasks_with_gaps(self):
        from ergon import fill as F
        self.assertEqual(sorted(F.due()), ["T-001", "T-002", "T-003", "T-004"])
        with self.patched():
            info, out = self.quiet(F.run, "sonnet", 1.0)
        self.check_shape(info)
        self.assertEqual((sorted(info["ran"]), sorted(info["wrote"]), info["cost"], info["warning"]),
                         (["T-001", "T-002", "T-003", "T-004"], ["T-001", "T-002", "T-003", "T-004"], 0.25, None))
        self.assertEqual(F.due(), {})
        self.ergon("new", "task", "Bare one", "--tier", "haiku")
        self.assertEqual(list(F.due()), ["T-005"])
        with self.patched():
            info, _ = self.quiet(F.run)
        self.assertEqual(self.calls[-1], ("fill", ["T-005"]))

    def test_tag_picks_only_stale_tags(self):
        from ergon import concepts as C
        self.assertEqual(C.due(), ["T-001", "T-002", "T-003", "T-004"])
        with self.patched():
            info, _ = self.quiet(C.run, "sonnet", 1.0)
        self.check_shape(info)
        self.assertEqual((sorted(info["wrote"]), info["cost"], info["warning"]),
                         (["T-001", "T-002", "T-003", "T-004"], 0.25, None))
        self.assertEqual(C.due(), [])
        self.edit("T-003")
        self.assertEqual(C.due(), ["T-003"])
        with self.patched():
            info, _ = self.quiet(C.run)
        self.assertEqual((info["ran"], list(info["wrote"])), (["T-003"], ["T-003"]))

    def test_quiz_picks_only_tasks_without_current_questions(self):
        from ergon import cli
        stamp(self.task_file("T-004"))  # not proposed: no quiz
        self.assertEqual(cli.quiz_due(), ["T-001", "T-002", "T-003"])
        with self.patched():
            info, _ = self.quiet(cli.quiz_run, "sonnet", 1.0)
        self.check_shape(info)
        self.assertEqual((info["ran"], sorted(info["wrote"]), info["cost"], info["warning"]),
                         (["T-001", "T-002", "T-003"], ["T-001", "T-002", "T-003"], 0.25, None))
        self.assertEqual(cli.quiz_due(), [])
        self.edit("T-001")
        self.assertEqual(cli.quiz_due(), ["T-001"])
        with self.patched():
            info, _ = self.quiet(cli.quiz_run)
        self.assertEqual((info["ran"], list(info["wrote"]), info["kept"]), (["T-001"], ["T-001"], 2))

    def test_quiz_skips_a_question_whose_correct_option_stands_out_by_length(self):
        from ergon import cli

        def reply(text, model, budget, who="grade", **kw):
            qs = [{"task": "T-001", "question": "Even", "options": ["The board", "The pages"], "answer": 0},
                  {"task": "T-002", "question": "Long", "answer": 0,
                   "options": ["The task model and every command that reads it", "The board"]}]
            return {"result": json.dumps(qs), "total_cost_usd": 0.25}
        with self.patched(reply):
            info, _ = self.quiet(cli.quiz_run)
        self.assertEqual([q["question"] for q in json.loads(info["path"].read_text())["questions"]], ["Even"])
        self.assertEqual((info["dropped"], info["missed"]), (1, ["T-002", "T-003", "T-004"]))

    def test_restate_picks_only_proposed_tasks_with_a_missing_or_stale_restatement(self):
        from ergon import cli
        self.assertEqual(cli.restate_due(), ["T-001", "T-002", "T-003", "T-004"])
        with self.patched():
            info, _ = self.quiet(cli.restate_run, "sonnet", 1.0)
        self.check_shape(info)
        self.assertEqual((sorted(info["wrote"]), info["cost"], info["warning"]),
                         (["T-001", "T-002", "T-003", "T-004"], 0.25, None))
        self.assertEqual(cli.restate_due(), [])
        self.edit("T-003")  # an edited brief's restatement is stale
        self.assertEqual(cli.restate_due(), ["T-003"])
        with self.patched():
            info, _ = self.quiet(cli.restate_run)
        self.assertEqual((self.calls[-1], list(info["wrote"])), (("restate", ["T-003"]), ["T-003"]))

    def test_mock_picks_only_visible_tasks_with_a_stale_mock(self):
        from ergon import mock as M
        self.assertEqual(M.due(), ["T-001", "T-003"])  # touch ergon/serve.py, in ui.serve
        with self.patched():
            info, _ = self.quiet(M.run, "sonnet", 1.0)
        self.check_shape(info)
        self.assertEqual((info["ran"], sorted(info["wrote"]), info["cost"], info["warning"]),
                         (["T-001", "T-003"], ["T-001", "T-003"], 0.5, None))
        self.assertEqual(M.due(), [])
        self.edit("T-003")
        self.assertEqual(M.due(), ["T-003"])

    def test_mock_with_no_ids_skips_a_current_mock_and_says_so(self):
        import argparse
        from ergon import mock as M
        with self.patched():
            self.quiet(M.run, todo=["T-001"])
            args = argparse.Namespace(ids=[], model="sonnet", budget=None)
            _, out = self.quiet(M.mock, args)
        self.assertEqual(self.calls[-1], ("mock", ["T-003"]))
        self.assertIn("skip T-001: mock current", out)
        out = self.ergon("mock").stdout  # both current now: no claude is run at all
        self.assertIn("every proposed task that touches a visible part has a current mock (T-001 T-003)", out)
        self.assertIn("default: proposed tasks that change something visible and have no current mock",
                      " ".join(self.ergon("mock", "-h").stdout.split()))

    def test_arch_picks_only_epics_with_a_stale_plan_and_needs_a_map(self):
        from unittest import mock
        from ergon import concepts as C
        from ergon import config as _config
        self.assertEqual(C.arch_due(), ["E-001"])
        with self.patched():
            info, _ = self.quiet(C.arch_run, "sonnet", 1.0)
        self.check_shape(info)
        self.assertEqual((info["ran"], list(info["wrote"]), info["cost"], info["warning"]),
                         (["E-001"], ["E-001"], 0.25, None))
        self.assertEqual(C.arch_due(), [])
        f = next((self.root / ".ergon/tasks" / "epics").rglob("EPIC.md"))
        f.write_text(f.read_text() + "\nMore of the plan.\n")
        self.assertEqual(C.arch_due(), ["E-001"])
        with mock.patch.object(_config, "CONCEPTS", None):
            self.assertEqual((C.arch_due(), C.due()), ([], []))

    def test_a_failed_claude_call_is_a_warning_not_an_exit(self):
        from ergon import cli
        from ergon import concepts as C
        from ergon import fill as F
        from ergon import grade as G
        from ergon import mock as M
        for name, run in (("grade", G.run), ("fill", F.run), ("tag", C.run), ("quiz", cli.quiz_run),
                          ("restate", cli.restate_run), ("mock", M.run), ("arch", C.arch_run)):
            with self.subTest(step=name), self.patched(self.broken):
                info, _ = self.quiet(run, "sonnet", 1.0)
                self.check_shape(info)
                self.assertIn(f"ergon {name}: claude failed (rate limited); nothing written", info["warning"])
                self.assertEqual((info["wrote"], info["cost"]), ({}, 0))
        self.assertEqual((sorted(F.due()), G.due(), C.due(), cli.quiz_due(), cli.restate_due(), M.due(),
                          C.arch_due()),
                         (["T-001", "T-002", "T-003", "T-004"], ["T-001", "T-002", "T-003", "T-004"],
                          ["T-001", "T-002", "T-003", "T-004"], ["T-001", "T-002", "T-003", "T-004"],
                          ["T-001", "T-002", "T-003", "T-004"], ["T-001", "T-003"], ["E-001"]))

    def test_quiz_and_restate_failures_name_the_parse_verdict(self):
        # T-404: like grade (T-403), a reply that doesn't parse says why, so a reply cut off
        # mid-JSON reads apart from a complete but misshapen one; the verdict is reply_verdict's
        from ergon import cli
        cut = '[{"task": "T-001", "question": "What'
        def cut_off(text, model, budget, who="grade", **kw):
            self.calls.append((who, []))
            return {"result": cut, "total_cost_usd": 0.25}
        with self.patched(cut_off):
            for name, run in (("quiz", cli.quiz_run), ("restate", cli.restate_run)):
                with self.subTest(step=name):
                    info, _ = self.quiet(run, "sonnet", 1.0)
                    self.check_shape(info)
                    self.assertIn(f"ergon {name}: claude's reply wasn't a JSON array ", info["warning"])
                    self.assertIn("(Unterminated string starting at char 31 of 36: "
                                  "the reply stops mid-JSON (truncated)); nothing written:", info["warning"])
                    self.assertEqual(info["wrote"], {})

    def test_the_commands_still_exit_non_zero_on_a_failed_call(self):
        r = self.ergon("grade", check=False, env=clean_env(PATH="/usr/bin:/bin"))
        self.assertEqual(r.returncode, 1)
        self.assertIn("ergon grade: claude reports no verified usage window", r.stderr)
        r = self.ergon("tag", check=False, env=clean_env(PATH="/usr/bin:/bin"))
        self.assertEqual(r.returncode, 1)
        self.assertIn("ergon tag: claude reports no verified usage window", r.stderr)


class TestPrep(PrepProject):
    """T-327: `ergon prep` runs fill, grade, tag, quiz, restate, mock, arch and diagram in that
    order, each only on what is stale and only when `prep` in .ergon/config.toml lists it, within --budget-total."""

    def prep(self, *argv):
        import argparse
        from ergon import prep as P
        args = argparse.Namespace(dry_run="--dry-run" in argv, model="sonnet", budget=1.0, budget_total=None)
        with self.patched():
            return self.quiet(P.prep, args)[1]

    def rows(self):
        from ergon import history as H
        return [r for r in H.read() if r.get("event") == "prepped"]

    def test_dry_run_lists_each_steps_stale_items_and_calls_nothing(self):
        out = self.prep("--dry-run")
        self.assertEqual(self.calls, [])
        self.assertIn("fill     would run on 4: T-001 T-002 T-003 T-004", out)
        self.assertIn("grade    would run on 4: T-001 T-002 T-003 T-004", out)
        self.assertIn("restate  would run on 4: T-001 T-002 T-003 T-004", out)
        self.assertIn("mock     would run on 2: T-001 T-003", out)
        self.assertIn("arch     would run on 1: E-001", out)
        self.assertIn("diagram  would run on 5: T-001 T-002 T-003 T-004 E-001", out)
        self.assertEqual(self.rows(), [])

    def test_runs_the_stale_steps_in_order_then_nothing_is_stale(self):
        out = self.prep()
        self.assertEqual([who for who, _ in self.calls],
                         ["fill", "grade", "tag", "quiz", "restate", "mock", "mock", "arch"] + ["diagram"] * 5)
        # grade.call is stood in for, so no call wrote window rows: nothing is measured (T-821)
        self.assertIn("fill     wrote T-001 T-002 T-003 T-004; not measured", out)
        self.assertIn("mock     wrote T-001 T-003; not measured", out)
        self.assertIn("total  not measured", out)
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["steps"], {"fill": 0.25, "grade": 0.25, "tag": 0.25, "quiz": 0.25,
                                            "restate": 0.25, "mock": 0.5, "arch": 0.25, "diagram": 1.25})
        self.assertEqual(rows[0]["cost"], 3.25)
        n = len(self.calls)
        out = self.prep("--dry-run")
        self.assertIn("nothing is stale; no call would be made", out)
        out = self.prep()
        self.assertIn("nothing is stale; no call made", out)
        self.assertEqual((len(self.calls), len(self.rows())), (n, 1))
        self.edit("T-002")  # an edited brief makes its grade, tags, quiz, restatement and diagram stale
        self.prep()
        self.assertEqual(self.calls[n:], [("grade", self.calls[n][1]), ("tag", ["T-002"]), ("quiz", ["T-002"]),
                                          ("restate", ["T-002"]), ("diagram", ["T-002"])])

    def test_each_step_shows_its_share_of_both_limits(self):
        """T-821: each step's line shows what its own calls took from the 5-hour and weekly limits,
        read from their window_call rows, and the total sums the steps. No line shows dollars."""
        import argparse
        from ergon import prep as P

        def measured(text, model, budget, who="grade", **kw):
            window_call({"5h": 1, "7d": 0.25})
            return self.fake(text, model, budget, who, **kw)
        args = argparse.Namespace(dry_run=False, model="sonnet", budget=None, budget_total=None)
        with self.patched(measured):
            out = self.quiet(P.prep, args)[1]
        self.assertIn("fill     wrote T-001 T-002 T-003 T-004; 5h 1%, 7d <1%", out)
        self.assertIn("mock     wrote T-001 T-003; 5h 2%, 7d <1%", out)  # two calls
        self.assertIn("diagram  wrote E-001 T-001 T-002 T-003 T-004; 5h 5%, 7d 1%", out)  # five calls
        self.assertIn("total  5h 13%, 7d 3%", out)
        self.assertNotRegex(out, r"\$\d")

    def test_a_step_left_out_of_prep_is_skipped_and_dry_run_says_off(self):
        cfg = self.root / ".ergon/config.toml"
        cfg.write_text(cfg.read_text() + 'prep = ["grade", "quiz"]\n')
        from ergon import config as _config
        _config.configure(self.root)
        out = self.prep("--dry-run")
        for s in ("fill", "tag", "restate", "mock", "arch", "diagram"):
            self.assertIn(f"{s:<7}  off (left out of prep in .ergon/config.toml)", out)
        self.assertIn("quiz     would run on 4", out)
        out = self.prep()
        self.assertEqual([who for who, _ in self.calls], ["grade", "quiz"])
        self.assertIn("fill     off (left out of prep in .ergon/config.toml)", out)
        self.assertEqual(self.rows()[0]["steps"], {"grade": 0.25, "quiz": 0.25})
        cfg.write_text(cfg.read_text().replace('prep = ["grade", "quiz"]', "prep = []"))
        _config.configure(self.root)
        self.assertIn("ergon prep: off", self.prep())
        cfg.write_text(cfg.read_text().replace("prep = []", 'prep = ["fill", "lint"]'))
        r = self.ergon("check", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("prep is a list of steps from", r.stderr)

    def test_prep_leaves_an_approved_briefs_digest_unchanged(self):
        from ergon import tasks as _tasks
        stamp(self.task_file("T-004"))
        before = _tasks.brief_digest(_tasks.parse(self.task_file("T-004")))
        self.prep()
        after = self.task_file("T-004").read_text()
        self.assertEqual(_tasks.brief_digest(_tasks.parse(self.task_file("T-004"))), before)
        self.assertRegex(after, r"(?m)^cod: \d+")  # grade and tag did write it, outside the digest
        self.assertRegex(after, r"(?m)^concepts: \[model\.tasks\]")
        self.assertNotIn("It does x.", after)  # fill never wrote its brief
        self.assertIn("It does x.", self.task_file("T-001").read_text())

    def test_no_new_step_starts_once_the_total_is_spent(self):
        import argparse
        from ergon import prep as P
        budgets = []
        def fake(text, model, budget, who="grade", **kw):
            budgets.append((who, budget))
            return self.fake(text, model, budget, who, **kw)
        args = argparse.Namespace(dry_run=False, model="sonnet", budget=5.0, budget_total=3.0)
        with self.patched(fake):
            _, out = self.quiet(P.prep, args)
        self.assertTrue(all(value == 3 for _, value in budgets))
        self.assertIn("total  not measured", out)

    def test_tag_batches_stop_at_total_cap(self):
        import argparse
        from unittest import mock
        from ergon import config, concepts, grade, prep
        for n in range(8):
            self.ergon("new", "task", f"Extra {n}", "--tier", "sonnet", "--touches", "ergon/tasks.py")
        config.PREP = ["tag"]
        original = concepts.run_batch
        calls = []

        def batch(tasks, cmap, model, budget):
            calls.append(list(tasks))
            if len(calls) > 1 and budget is not None:
                raise grade.CapExhausted("cap spent")
            return original(tasks, cmap, model, budget)

        args = argparse.Namespace(dry_run=False, model="sonnet", budget=None, budget_total=1.0)
        with self.patched(), mock.patch.object(concepts, "run_batch", side_effect=batch):
            result, _ = self.quiet(prep.prep, args)
        self.assertIsNone(result)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.rows()[-1]["steps"]["tag"], 0.25)
        for n in range(1, 13):
            self.edit(f"T-{n:03d}")
        calls.clear()
        args.budget_total = None
        with self.patched(), mock.patch.object(concepts, "run_batch", side_effect=batch):
            self.quiet(prep.prep, args)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.rows()[-1]["steps"]["tag"], 0.5)

    def test_the_command_and_its_setting_are_documented(self):
        flat = lambda t: " ".join(t.split())
        out = flat(self.ergon("-h").stdout)
        self.assertIn("ergon prep [--dry-run] [--model sonnet] [--budget PCT] [--budget-total PCT]", out)
        self.assertIn("`prep = []` turns prep off", out)
        for doc, raw in (("docs/commands.md", (ERGON.parent / "docs/commands.md").read_text()), ("SKILL.md", skill_docs())):
            text = flat(raw)
            self.assertIn("ergon prep", text, doc)
            self.assertIn('prep = ["fill", "grade", "tag", "quiz", "restate", "mock", "arch", "diagram"]', text, doc)

    def test_an_unknown_model_with_two_providers_is_one_line_naming_each_reason(self):
        import argparse
        from unittest.mock import patch
        from ergon import config as _config
        from ergon import prep as P
        fake_lookups(self)
        args = argparse.Namespace(dry_run=False, model="bogus", budget=1.0, budget_total=None)
        with patch.object(_config, "PROVIDERS", ["claude", "codex"]), self.patched():
            with self.assertRaises(SystemExit) as caught:
                self.quiet(P.prep, args)
        message = str(caught.exception.code)
        self.assertEqual(self.calls, [])  # no call was made
        self.assertNotIn("\n", message)
        self.assertTrue(message.startswith("ergon prep: --model bogus: no listed provider lists this model"), message)
        self.assertIn("claude: the Claude Code initialize lookup lists no bogus model", message)
        self.assertIn("codex: the `codex debug models` lookup lists no bogus model", message)


class TestStops(PrepProject):
    """T-765: a usage limit, an outage or a second Ctrl-C ends a prep run's loop of calls."""
    FIVE = ["T-001", "T-002", "T-003", "T-004", "T-005"]

    def helper(self, *results):
        """runner.helper stood in for: returns `results` in turn, the last one for every later call."""
        from unittest import mock
        from ergon import runner
        left = list(results)
        patched = mock.patch.object(runner, "helper", side_effect=lambda *a, **kw: left.pop(0) if left[1:] else left[0])
        self.addCleanup(patched.stop)
        return patched.start()

    def stops(self):
        from ergon import runner
        return {"limited": runner.Result(failure="claude failed (You've hit your session limit)",
                                         limited={"text": "You've hit your session limit", "resets_at": 1797534600}),
                "offline": runner.Result(failure="claude failed (API Error)", offline={"text": "API Error"}),
                "killed": runner.Result(failure=runner.KILLED_WHY, killed=True)}

    def check(self, run, who, todo):
        from ergon import grade as G
        for kind, result in self.stops().items():
            with self.subTest(step=who, kind=kind):
                call = self.helper(result)
                info, _ = self.quiet(run, "sonnet", None, todo)
                self.assertEqual(call.call_count, 1)
                self.assertEqual((info["ran"], info["skipped"]), (todo[:1], todo[1:]))
                stop = G.stop_of(info["warning"])
                self.assertEqual((stop["kind"], stop["cli"]), (kind, "claude"))
                self.assertIn(f"ergon {who}: skipped {' '.join(todo[1:])}:", info["warning"])
                if "failed" in info:
                    self.assertEqual(list(info["failed"]), todo[:1])

    def test_diagram_stops_at_the_first_limit(self):
        from ergon import diagram as D
        todo = D.due()
        self.assertEqual(len(todo), 5)
        self.check(D.run, "diagram", todo)

    def test_mock_stops_at_the_first_limit(self):
        from ergon import mock as M
        self.ergon("new", "task", "Board row", "--tier", "sonnet", "--touches", "ergon/serve.py")
        self.check(M.run, "mock", self.FIVE)

    def test_arch_stops_at_the_first_limit(self):
        from ergon import concepts as C
        self.ergon("new", "epic", "Make it smaller")
        self.check(C.arch_run, "arch", ["E-001", "E-002"])

    def test_another_failure_lets_the_next_item_run_and_a_later_limit_still_leads_the_warning(self):
        from ergon import diagram as D, grade as G, mock as M, runner
        for who, run in (("diagram", D.run), ("mock", M.run)):
            with self.subTest(step=who):
                call = self.helper(runner.Result(failure="claude took over 5 min"), self.stops()["limited"])
                info, _ = self.quiet(run, "sonnet", None, self.FIVE[:4])
                self.assertEqual(call.call_count, 2)
                self.assertEqual((list(info["failed"]), info["skipped"]), (["T-001", "T-002"], ["T-003", "T-004"]))
                self.assertEqual(G.stop_of(info["warning"]),
                                 {"kind": "limited", "cli": "claude", "resets_at": 1797534600.0})
                self.assertIn("claude took over 5 min", info["warning"])

    def test_prep_skips_the_later_steps_of_a_stopped_provider_only(self):
        from unittest import mock
        from ergon import config as _config, prep as P, runner
        with mock.patch.object(_config, "BUDGET_CAP", None), \
                mock.patch.object(_config, "PREP", ["grade", "restate", "diagram"]), \
                mock.patch.object(_config, "TIER_SETTINGS", {"easy": {"cli": "codex", "model": "test-model"}}):
            for kind, steps in (("limited", ["grade", "restate"]), ("offline", ["grade", "restate"]),
                                ("killed", ["grade"])):
                with self.subTest(kind=kind):
                    call = self.helper(self.stops()[kind], runner.Result(text="[]"))
                    got, _ = self.quiet(P.run)
                    self.assertEqual((list(got["steps"]), call.call_count), (steps, len(steps)))
                    self.assertEqual(got["skipped"]["diagram"],
                                     runner.KILLED_WHY if kind == "killed" else "waiting for the provider")

    def test_after_a_kill_no_loop_starts_a_process(self):
        import threading
        from unittest import mock
        from ergon import diagram as D, prep as P, runner
        with mock.patch.object(runner, "KILL_ALL", threading.Event()), \
                mock.patch.object(runner.subprocess, "Popen") as start, \
                mock.patch.object(runner.subprocess, "run") as run:
            runner.KILL_ALL.set()
            info, _ = self.quiet(D.run, "sonnet", None, self.FIVE[:4])
            self.assertEqual((info["ran"], info["skipped"]), (["T-001"], ["T-002", "T-003", "T-004"]))
            self.assertEqual(self.quiet(P.run)[0]["steps"], {})
        start.assert_not_called()
        run.assert_not_called()


class TestHelperRoutes(PrepProject):
    """T-855: every helper call reads its tier from the [helpers] table, and a default is never
    passed on as an explicit model."""
    HELPERS = {"intent": "easy", "restate": "easy", "epic_questions": "easy",
               "fill": "medium", "grade": "medium", "tag": "medium", "quiz": "medium", "mock": "medium",
               "arch": "medium", "diagram": "medium", "learn": "medium", "narrow": "medium", "seed": "medium",
               "journal": "medium", "breakdown": "hard", "diagnose": "hard"}

    def configure(self, text):
        """Configure the project with `text` after its own config. The module's routing state comes back after the test."""
        from unittest import mock
        from ergon import config as _config
        for name in ("HELPERS", "TIER_SETTINGS", "MODELS"):
            patched = mock.patch.object(_config, name, getattr(_config, name))
            patched.start()
            self.addCleanup(patched.stop)
        f = self.root / ".ergon/config.toml"
        self.base = getattr(self, "base", None) or f.read_text()
        f.write_text(self.base + text)
        _config.configure(self.root)

    def routes(self, text='{"change": false}'):
        """runner.helper stood in for: it records each call's (cli, model) and replies `text`."""
        from unittest import mock
        from ergon import runner
        seen = []

        def helper(prompt, route, budget, timeout, **kw):
            seen.append((route.cli, route.model))
            return runner.Result(text=text, cost=0.1)
        patched = mock.patch.object(runner, "helper", side_effect=helper)
        patched.start()
        self.addCleanup(patched.stop)
        return seen

    def models(self):
        """grade.call stood in for: it records the model each call was given, then replies as self.fake."""
        seen = []

        def call(text, model, budget, who="grade", **kw):
            seen.append((who, model))
            return self.fake(text, model, budget, who, **kw)
        return seen, self.patched(call)

    def test_a_helpers_line_runs_arch_on_the_hard_tiers_provider_and_model(self):
        import argparse
        from ergon import concepts as C
        for cli, model in (("claude", "claude-hard-test"), ("codex", "gpt-hard-test")):
            with self.subTest(cli=cli):
                self.configure(f'[helpers]\narch = "hard"\n[tiers.hard]\ncli = "{cli}"\nmodel = "{model}"\n')
                seen = self.routes()
                _, out = self.quiet(C.arch, argparse.Namespace(id="E-001", model=None, budget=None))
                self.assertEqual(seen, [(cli, model)])
                self.assertIn(f"ergon arch: asking {model} about E-001", out)

    def test_with_no_helpers_table_each_helper_takes_its_default_tier(self):
        from ergon import config as _config, runner
        self.configure('[tiers.easy]\ncli = "codex"\nmodel = "m-easy"\n[tiers.medium]\nmodel = "m-medium"\n'
                       '[tiers.hard]\ncli = "codex"\nmodel = "m-hard"\n')
        self.assertEqual(_config.HELPERS, self.HELPERS)
        want = {"easy": ("codex", "m-easy"), "medium": ("claude", "m-medium"), "hard": ("codex", "m-hard")}
        for name, tier in self.HELPERS.items():
            route = runner.helper_route(name)
            self.assertEqual((route.cli, route.model), want[tier], name)

    def test_prep_gives_each_step_the_route_of_its_own_line(self):
        from unittest import mock
        from ergon import config as _config, prep as P
        self.configure('[helpers]\ngrade = "hard"\nrestate = "medium"\n[tiers.easy]\nmodel = "m-easy"\n'
                       '[tiers.medium]\nmodel = "m-medium"\n[tiers.hard]\nmodel = "m-hard"\n')
        seen = self.routes("[]")
        with mock.patch.object(_config, "PREP", ["grade", "restate"]), mock.patch.object(_config, "BUDGET_CAP", None):
            _, out = self.quiet(P.run)
        self.assertEqual(seen, [("claude", "m-hard"), ("claude", "m-medium")])
        self.assertIn("ergon grade: asking m-hard about", out)
        self.assertIn("ergon restate: asking m-medium about", out)

    def test_without_model_the_call_gets_no_explicit_model(self):
        import argparse
        from unittest import mock
        from ergon import cli, config as _config, prep as P, seed as S
        seen, patched = self.models()
        old = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, old)
        with patched:
            for argv, want in ((["restate"], None), (["restate", "--all", "--model", "custom"], "custom")):
                with mock.patch.object(sys, "argv", ["ergon", *argv]):
                    self.quiet(cli.main)
                self.assertEqual(seen.pop(), ("restate", want))
            self.edit("T-001")
            with mock.patch.object(_config, "PREP", ["grade", "restate"]), mock.patch.object(_config, "BUDGET_CAP", None):
                self.quiet(P.run)
            self.assertEqual(seen, [("grade", None), ("restate", None)])
            seen.clear()
            with mock.patch.object(_config, "CONCEPTS", None), self.assertRaises(SystemExit):
                self.quiet(S.seed, argparse.Namespace(model=None, budget=None, dry_run=False))
            self.assertEqual(seen, [("seed", None)])


class TestPrepChooser(PrepProject):
    """T-873: with two providers listed, each prep step asks the chooser once, and a limit on one
    provider moves the later steps to the other."""

    def prepped(self):
        from ergon import history as H
        return [r for r in H.read() if r.get("event") == "prepped"]

    def test_each_step_asks_once_and_the_row_names_each_steps_route(self):
        from unittest import mock
        from ergon import config as _config, prep as P
        from test_grade import two_providers
        _, choices, calls = two_providers(self, {"claude": (10, 10), "codex": (5, 5)}, helper_text="[]")
        with mock.patch.object(_config, "PREP", ["grade", "restate"]):
            got, _ = self.quiet(P.run)
        self.assertEqual(list(got["steps"]), ["grade", "restate"])
        self.assertEqual(set(calls), {("codex", "terra"), ("codex", "luna")})
        # one lookup per step, of the step's tier and kind, however many calls the step makes
        self.assertEqual([c.args for c in choices.call_args_list], [("medium", "text"), ("easy", "text")])
        [row] = self.prepped()
        self.assertEqual((row["models"], row["providers"]),  # T-915: the exact models
                         ({"grade": "gpt-6.1-terra", "restate": "gpt-6-luna"}, {"grade": "codex", "restate": "codex"}))

    def test_after_a_limit_the_later_steps_run_on_the_other_provider(self):
        from unittest import mock
        from ergon import config as _config, prep as P, runner
        from test_grade import two_providers
        state, choices, calls = two_providers(self, {"claude": (10, 10), "codex": (50, 50)}, helper_text="[]")
        state["results"].append(runner.Result(failure="claude failed (You've hit your session limit)",
                                              limited={"text": "You've hit your session limit", "resets_at": 1797534600}))
        with mock.patch.object(_config, "PREP", ["grade", "restate"]):
            got, _ = self.quiet(P.run)
        self.assertEqual(list(got["steps"]), ["grade", "restate"])
        self.assertIn("[Claude limited", got["steps"]["grade"]["warning"])
        self.assertEqual(calls[0], ("claude", "sonnet"))
        self.assertEqual(set(calls[1:]), {("codex", "luna")})
        self.assertEqual(choices.call_count, 2)
        self.assertEqual(choices.call_args.kwargs["held"], {"claude": "waiting for the provider"})
        [row] = self.prepped()
        self.assertEqual((row["models"], row["providers"]),
                         ({"grade": "claude-sonnet-5-5", "restate": "gpt-6-luna"}, {"grade": "claude", "restate": "codex"}))

    def test_a_step_with_no_provider_left_is_skipped_and_names_why(self):
        from unittest import mock
        from ergon import config as _config, prep as P
        from test_grade import two_providers
        state, _, calls = two_providers(self, helper_text="[]")
        state["installed"] = set()
        with mock.patch.object(_config, "PREP", ["grade", "restate"]):
            got, _ = self.quiet(P.run)
        self.assertEqual((got["steps"], calls, self.prepped()), ({}, [], []))
        self.assertIn("no listed provider can take this text call: claude: claude is not on PATH", got["skipped"]["grade"])

    def test_stats_and_the_spend_read_older_and_newer_rows(self):
        from ergon import history as H, tasks as T
        H.record("prepped", None, models={"grade": "sonnet"}, cost=0.5, steps={"grade": 0.5})  # before T-873
        H.record("learned", None, by="dispatch", model="sonnet", cost=0.25, ok=True, asked=[])  # before T-873
        H.record("prepped", None, models={"grade": "terra"}, providers={"grade": "codex"}, cost=0.5, steps={"grade": 0.5})
        H.record("learned", None, by="dispatch", provider="codex", model="terra", cost=0.25, ok=True, asked=[])
        for event in ("graded", "filled", "tagged"):  # before T-915: a family name and no provider
            H.record(event, None, tasks=[], model="sonnet", cost=0.25, dropped=0)
        self.assertEqual(sum(cost for _, cost in H.spend(H.read())), 1.5)
        self.assertIn("dispatch", T.dispatch_view()["line"])
        self.assertEqual(self.ergon("stats").returncode, 0)
        self.assertEqual(self.ergon("report").returncode, 0)


class TestStandaloneChooser(PrepProject):
    """T-884: with two providers listed, each standalone prep command asks the chooser once. Its
    "asking" message and its record name the route its calls used."""

    def run_command(self, who, command, **args):
        """Run `command` where the chooser picks codex, not the tier's own claude route.
        Returns (output, model) after checking the one lookup and the one route."""
        from unittest import mock
        from ergon import runner
        from test_grade import two_providers
        _, choices, _ = two_providers(self, {"claude": (10, 80), "codex": (50, 50)})
        routes = []

        def helper(prompt, route, budget, timeout, **kw):
            routes.append((route.cli, route.model))
            return runner.Result(text=self.fake(prompt, None, budget, who)["result"], cost=0.01)

        args = argparse.Namespace(model=None, budget=None, dry_run=False, **args)
        with mock.patch.object(runner, "helper", side_effect=helper):
            _, out = self.quiet(command, args)
        self.assertEqual(choices.call_count, 1, routes)
        [(cli, model)] = set(routes)
        self.assertEqual(cli, "codex")
        self.calls_made = len(routes)
        return out, model

    def records(self, folder):
        from ergon import config as _config
        return [json.loads(p.read_text()) for p in sorted((_config.RUNS / folder).glob("*.json"))]

    def test_fill_runs_every_batch_on_one_route(self):
        from unittest import mock
        from ergon import fill as F
        with mock.patch.object(F, "BATCH", 2):
            out, model = self.run_command("fill", F.fill, ids=[], epic=None)
        self.assertEqual(self.calls_made, 2)
        self.assertEqual(out.count(f"ergon fill: asking {model} about"), 2)
        self.assertEqual(self.records("fill")[0]["model"], model)
        self.assertEqual(self.row("filled"), ("codex", "gpt-6.1-terra"))

    def row(self, event):
        """The provider and model of the run's one `event` row (T-915)."""
        from ergon import history as H
        [row] = [r for r in H.read() if r.get("event") == event]
        return row["provider"], row["model"]

    def test_the_graded_row_names_the_exact_codex_model(self):
        from ergon import grade as G
        self.run_command("grade", G.grade, per=4, epic=None, all=False)
        self.assertEqual(self.row("graded"), ("codex", "gpt-6.1-terra"))

    def test_a_reader_row_and_a_text_row_name_the_model_their_call_launches(self):
        from ergon import grade as G, runner
        from test_ergon import fake_lookups
        fake_lookups(self, claude={}, codex={"terra": ("gpt-9-terra", None)})
        route = runner.Route("codex", "terra")
        self.assertEqual(G.row_fields("fill", route)["model"], "gpt-9-terra")  # the CLI's lookup
        self.assertEqual(G.row_fields("grade", route)["model"], "gpt-6.1-terra")  # the proven catalog
        # a Claude alias that the lookup cannot find stays as written
        self.assertEqual(G.row_fields("grade", runner.Route("claude", "sonnet")),
                         {"provider": "claude", "model": "sonnet"})

    def test_tag_runs_every_batch_on_one_route(self):
        from unittest import mock
        from ergon import concepts as C
        with mock.patch.object(C, "BATCH", 2):
            out, model = self.run_command("tag", C.tag, ids=[], all=False, budget_total=None)
        self.assertGreater(self.calls_made, 1)
        self.assertEqual(out.count(f"ergon tag: asking {model} about"), self.calls_made)
        self.assertEqual(self.records("tag")[0]["model"], model)
        self.assertEqual(self.row("tagged"), ("codex", "gpt-6.1-terra"))

    def test_mock_runs_every_task_on_one_route(self):
        from ergon import mock as M
        out, model = self.run_command("mock", M.mock, ids=["T-001", "T-003"])
        self.assertEqual(self.calls_made, 2)
        self.assertEqual(out.count(f"ergon mock: asking {model} about"), 2)
        self.assertEqual([M.latest_mock(i)[1]["model"] for i in ("T-001", "T-003")], [model, model])

    def test_diagram_runs_every_item_on_one_route(self):
        from ergon import diagram as D
        out, model = self.run_command("diagram", D.diagram, ids=["T-001", "T-002"])
        self.assertEqual(self.calls_made, 2)
        self.assertEqual(out.count(f"ergon diagram: asking {model} about"), 2)
        self.assertEqual([D.latest_diagram(i)[1]["model"] for i in ("T-001", "T-002")], [model, model])

    def test_quiz_names_the_route_it_used(self):
        from ergon import cli, serve
        out, model = self.run_command("quiz", cli.quiz, all=False, per=cli.QUIZ_PER)
        self.assertIn(f"ergon quiz: asking {model} about", out)
        self.assertEqual(serve.latest_quiz()[1]["model"], model)

    def test_restate_names_the_route_it_used(self):
        from ergon import cli, serve
        out, model = self.run_command("restate", cli.restate, all=False)
        self.assertIn(f"ergon restate: asking {model} about", out)
        self.assertEqual({e["model"] for e in serve.load_restatements().values()}, {model})

    def test_arch_names_the_route_it_used(self):
        from ergon import concepts as C
        out, model = self.run_command("arch", C.arch, id="E-001")
        self.assertIn(f"ergon arch: asking {model} about E-001", out)
        self.assertEqual(C.latest_arch("E-001")[1]["model"], model)


class TestDispatchPrep(PrepProject):
    """T-328: each dispatch scan that finds stale prep work runs one prep job in a --jobs slot,
    within --budget-total; not while the cap is spent, the usage limit holds or prep is off."""

    def setUp(self):
        super().setUp()
        cfg = self.root / ".ergon/config.toml"
        self.bindir = Path(self.tmp.name) / "bin"
        self.bindir.mkdir()
        (self.bindir / "claude").write_text("#!/bin/sh\nexit 1\n")  # dispatch wants one on PATH; prep calls grade.call
        (self.bindir / "claude").chmod(0o755)
        from ergon import config as _config
        _config.configure(self.root)

    def dispatch(self, fn=None, **kw):
        import argparse
        from unittest import mock
        from ergon import dispatch as D
        a = dict(tier=None, epic=None, ids=None, max=None, jobs=3, permission_mode="auto", timeout=60,
                 budget=1.0, budget_total=None, budget_pct=100, watch=False, interval=0.05, escalate=False,
                 until_done=0, dry_run=False)
        a.update(kw)
        from ergon import runner
        snapshot = {name: {"used": 10, "reset": time.time() + span}
                    for name, span in (("5h", 18000), ("7d", 604800))}
        with self.patched(fn), mock.patch.dict(os.environ, {"PATH": f"{self.bindir}:{os.environ['PATH']}"}), \
                mock.patch.object(runner, "usage_windows", return_value=snapshot):
            return self.quiet(D.dispatch, argparse.Namespace(**a))[1]

    def prepped(self):
        from ergon import history as H
        return [r for r in H.read() if r.get("event") == "prepped"]

    def test_codex_prep_recovers_without_a_claude_probe(self):
        import json
        from unittest.mock import patch
        from ergon import codex, config, grade, limits

        def reply(prompt, model, timeout):
            if request.call_count == 1:
                raise codex.TextError("connection failed", transport=True)
            lines = prompt.split("Pairs (a vs b):\n", 1)[1].strip().splitlines()
            pairs = [line.split(" vs ") for line in lines]
            return json.dumps({"pairs": [{"a": a, "b": b, "winner": "a"} for a, b in pairs]})

        with patch.object(config, "PREP", ["grade"]), \
                patch.object(config, "TIER_SETTINGS", {"medium": {"cli": "codex", "model": "test-model"}}), \
                patch.object(limits, "enabled", return_value=True), patch.object(limits, "probe") as measure, \
                patch.object(limits, "reachable") as probe, patch.object(codex, "text", side_effect=reply) as request:
            out = self.dispatch(fn=grade.call, budget=None)
        self.assertEqual(request.call_count, 2, out)
        self.assertIn("outage   Codex", out)
        self.assertIn("grade wrote T-001 T-002 T-003 T-004", out)
        measure.assert_not_called()
        probe.assert_not_called()

    def test_a_helpers_limit_pauses_its_own_provider(self):
        from unittest.mock import patch
        from ergon import config, grade, limits, runner
        reset = int(time.time()) + 3600
        for cli, name, at in (("claude", "Claude", reset), ("claude", "Claude", None), ("codex", "Codex", reset)):
            with self.subTest(cli=cli, at=at), patch.object(config, "PREP", ["grade", "quiz"]), \
                    patch.object(config, "TIER_SETTINGS", {"medium": {"cli": cli, "model": "test-model"}}), \
                    patch.object(limits, "probe", return_value={"resets_at": reset}), \
                    patch.object(runner, "helper", return_value=runner.Result(
                        failure="usage limit", limited={"text": "usage limit", "resets_at": at})) as call, \
                    contextlib.redirect_stderr(io.StringIO()) as err:
                out = self.dispatch(fn=grade.call, budget=None, max=1)
                self.assertEqual(call.call_count, 1, out)
                self.assertIn(f"ergon grade: [{name} limited {at or 0}] usage limit", err.getvalue())
                paused = f"the usage limit is hit: nothing launches before {limits.clock(reset)}"
                (self.assertIn if cli == "claude" else self.assertNotIn)(paused, out)

    def test_a_second_interrupt_kills_the_helper_and_starts_no_other(self):
        import threading
        from unittest.mock import patch
        from ergon import config, grade, runner
        log = Path(self.tmp.name) / "helpers"
        (self.bindir / "claude").write_text(f"#!/bin/sh\necho $$ >> '{log}'\nexec sleep 60\n")

        def interrupt():
            end = time.monotonic() + 30
            while not log.exists() and time.monotonic() < end:
                time.sleep(0.05)
            for _ in range(2):
                os.kill(os.getpid(), signal.SIGINT)
                time.sleep(0.3)
        sender = threading.Thread(target=interrupt)
        with patch.object(config, "PREP", ["mock", "diagram"]), patch.object(runner, "KILL_ALL", threading.Event()), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            begun = time.monotonic()
            sender.start()
            out = self.dispatch(fn=grade.call, budget=None)
            took = time.monotonic() - begun
            sender.join()
        self.assertEqual(len(log.read_text().split()), 1, out)
        self.assertLess(took, 50)  # the helper sleeps for 60 seconds
        self.assertIn("ergon mock: [Claude killed] killed by a second Ctrl-C", err.getvalue())
        self.assertFalse(runner.PROCS)
        with self.assertRaises(ProcessLookupError):
            os.kill(int(log.read_text()), 0)

    def test_a_plain_run_runs_one_prep_job_and_its_summary_shows_the_cost(self):
        out = self.dispatch(dry_run=True)
        self.assertIn("would run  prep  fill on T-001 T-002 T-003 T-004; grade on T-001 T-002 T-003 T-004", out)
        self.assertIn("arch on E-001", out)
        self.assertIn("diagram on T-001 T-002 T-003 T-004 E-001", out)
        self.assertEqual(self.calls, [])
        out = self.dispatch()
        self.assertEqual([who for who, _ in self.calls],
                         ["fill", "grade", "tag", "quiz", "restate", "mock", "mock", "arch"] + ["diagram"] * 5)
        self.assertIn("1 prep run(s), not measured: wrote E-001, T-001, T-002, T-003, T-004", out)
        self.assertEqual(len(self.prepped()), 1)
        n = len(self.calls)
        out = self.dispatch()  # nothing stale: no job, no call
        self.assertEqual(len(self.calls), n)
        self.assertNotIn("prep run(s)", out)
        self.assertNotIn("would run  prep", self.dispatch(dry_run=True))

    def test_the_summary_and_the_prepped_line_show_the_share(self):
        """T-821: the prepped line and the prep summary show what prep's calls took from both limits.
        The cap here is 1%, so each call reads 0 points: measured, so "<1%", not free."""
        def measured(text, model, budget, who="grade", **kw):
            window_call({"5h": 0, "7d": 0})
            return self.fake(text, model, budget, who, **kw)
        out = self.dispatch(measured)
        self.assertIn("diagram wrote E-001 T-001 T-002 T-003 T-004  5h <1%, 7d <1%", out)  # the "prepped" line
        self.assertIn("1 prep run(s), 5h <1%, 7d <1%: wrote", out)

    def test_its_cost_counts_toward_the_budget_total(self):
        budgets = []

        def fake(text, model, budget, who="grade", **kw):
            budgets.append((who, budget))
            return self.fake(text, model, budget, who, **kw)
        out = self.dispatch(fake, budget=5, budget_total=3)
        self.assertTrue(all(value == 3 for _, value in budgets))
        self.assertIn("1 prep run(s), not measured", out)

    def test_no_prep_when_the_cap_is_spent_the_limit_holds_or_it_is_off(self):
        from unittest import mock
        from ergon import config as _config
        from ergon import limits as _limits
        from ergon import history
        history.record("window_call", call="previous", provider="claude", ended=time.time(), points={"5h": 1, "7d": 1})
        out = self.dispatch(budget_total=1.0)
        self.assertEqual(self.calls, [])
        self.assertNotIn("prep run(s)", out)
        # the usage limit holds: a parked task, and the probe says the limit is still on
        self.ergon("new", "task", "Parked", "--tier", "sonnet", "--touches", "a.py")
        f = self.task_file("T-005")
        reset = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3600))
        f.write_text(f.read_text().replace("status: proposed", f"status: blocked\nlimited: {reset} worker"))
        cfg = self.root / ".ergon/config.toml"
        cfg.write_text(cfg.read_text().replace("limit_probe = false\n", ""))
        _config.configure(self.root)
        with mock.patch.object(_limits, "probe", lambda: None), \
                mock.patch.object(_limits, "active", lambda now=None: {"limited": {"resets_at": time.time() + 3600}}):
            out = self.dispatch(max=1)
        self.assertIn("still limited", out)
        self.assertEqual(self.calls, [])
        cfg.write_text(cfg.read_text().replace("prep = []\n", "") + "limit_probe = false\nprep = []\n")
        _config.configure(self.root)
        self.assertNotIn("would run  prep", self.dispatch(dry_run=True))
        self.dispatch(max=1)  # max: a drain would wait for T-005's reset
        self.assertEqual((self.calls, self.prepped()), ([], []))

    def test_a_failing_step_is_not_asked_again_until_its_brief_changes(self):
        from unittest import mock
        from ergon import prep as P
        calls, scans = [], []
        real_due = P.due

        def failing(text, model, budget, who="grade", **kw):
            calls.append((who, "T-002" in text))
            raise SystemExit(f"ergon {who}: claude failed (rate limited); nothing written")

        def due():
            scans.append(1)
            if len(scans) == 8:  # a few scans in: a human edits T-002's brief
                self.edit("T-002")
            if len(scans) == 16:  # and later stops the watch
                os.kill(os.getpid(), signal.SIGINT)
            return real_due()
        with mock.patch.object(P, "due", due):
            out = self.dispatch(failing, watch=True, budget_total=5.0)
        self.assertGreaterEqual(len(scans), 16)
        rows = self.prepped()
        self.assertEqual(len(rows), 2, out)  # once at the start, once after the edit; not every scan
        self.assertEqual(rows[0]["cost"], 0)
        first = len(calls) // 2
        self.assertEqual(calls[:first], calls[first:])  # the second job asked the same steps again
        self.assertIn("2 prep run(s), not measured", out)

    def test_docs_say_when_dispatch_runs_prep(self):
        flat = lambda t: " ".join(t.split())
        for doc, raw in (("docs/commands.md", (ERGON.parent / "docs/commands.md").read_text()), ("SKILL.md", skill_docs())):
            text = flat(raw)
            self.assertIn("`would run prep`", text, doc)  # flattened: the line itself has two spaces
            self.assertIn("each dispatch scan", text, doc)
