"""Tests for `ergon priority` (split from test_ergon.py, T-436); shared fixtures live in test_ergon.py.

Run: python3 tests/run_parallel.py (in parallel), or python3 -m unittest discover -s tests
"""
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_ergon import DispatchProject, Project, clean_env, history, stamp  # noqa: E402


class TestPriority(unittest.TestCase):
    @staticmethod
    def mk(*specs):
        return {s["id"]: {"tier": "medium", "status": "ready", **s} for s in specs}

    def test_unblocks_chain_and_diamond(self):
        from ergon.priority import unblocks
        ts = self.mk({"id": "A"}, {"id": "B", "depends": ["A"]}, {"id": "C", "depends": ["B"]})
        self.assertEqual(unblocks(ts["A"], ts), 2)
        ts = self.mk({"id": "A"}, {"id": "B", "depends": ["A"]}, {"id": "C", "depends": ["A"]},
                     {"id": "D", "depends": ["B", "C"]})
        self.assertEqual(unblocks(ts["A"], ts), 3)

    def test_unblocks_skips_closed(self):
        from ergon.priority import unblocks
        ts = self.mk({"id": "A"}, {"id": "B", "depends": ["A"], "status": "done"},
                     {"id": "C", "depends": ["A"], "status": "dropped"}, {"id": "D", "depends": ["A"]})
        self.assertEqual(unblocks(ts["A"], ts), 1)

    def test_unblocks_stops_at_closed_link(self):
        # C waits on B, not on A: a done or dropped B means finishing A unblocks nothing.
        from ergon.priority import unblocks
        for status, want in (("done", 0), ("dropped", 0), ("ready", 2)):
            ts = self.mk({"id": "A"}, {"id": "B", "depends": ["A"], "status": status},
                         {"id": "C", "depends": ["B"]})
            self.assertEqual(unblocks(ts["A"], ts), want, status)

    def test_unblocks_cycle_terminates(self):
        from ergon.priority import unblocks
        ts = self.mk({"id": "A", "depends": ["B"]}, {"id": "B", "depends": ["A"]})
        self.assertEqual(unblocks(ts["A"], ts), 1)

    def test_cod_neutral_and_clamped(self):
        from ergon.priority import cod
        for v in (None, "", "junk", "nan"):
            self.assertEqual(cod({"cod": v}), 50)
        self.assertEqual(cod({}), 50)
        self.assertEqual(cod({"cod": "80"}), 80)
        self.assertEqual(cod({"cod": 150}), 100)
        self.assertEqual(cod({"cod": "-5"}), 0)

    def test_score(self):
        from ergon.priority import score
        ts = self.mk({"id": "A", "cod": "30"}, {"id": "B", "depends": ["A"]})
        self.assertEqual(score(ts["A"], ts), (30 + 60) / 3)

    def test_sonnet_with_two_dependents_outranks_haiku_at_mid_cod(self):
        from ergon.priority import score
        ts = self.mk({"id": "A", "cod": 50}, {"id": "B", "depends": ["A"]}, {"id": "C", "depends": ["A"]},
                     {"id": "H", "tier": "easy", "cod": 50})
        self.assertGreater(score(ts["A"], ts), score(ts["H"], ts))

    def test_ids_order_numerically_past_999(self):
        from ergon.priority import sort_key
        from ergon.tasks import id_key
        ts = self.mk({"id": "T-1000", "cod": 50}, {"id": "T-999", "cod": 50})
        order = sorted(ts.values(), key=lambda t: sort_key(t, ts))
        self.assertEqual([t["id"] for t in order], ["T-999", "T-1000"])
        # Listings use id_key directly.
        self.assertEqual(sorted(["E-1000", "E-999", "E-2"], key=id_key), ["E-2", "E-999", "E-1000"])
        self.assertEqual(sorted(["T-x", "T-10", None], key=id_key), [None, "T-10", "T-x"])

    def test_equal_score_tie_breaks_on_tier_then_id(self):
        from ergon.priority import sort_key
        # haiku cod 20 -> 20; sonnet cod 60 -> 20
        ts = self.mk({"id": "T-9", "tier": "easy", "cod": 20}, {"id": "T-2", "cod": 60},
                     {"id": "T-1", "cod": 60})
        order = sorted(ts.values(), key=lambda t: sort_key(t, ts))
        self.assertEqual([t["id"] for t in order], ["T-9", "T-1", "T-2"])

    def test_digest_ignores_priority_fields(self):
        from ergon.tasks import brief_digest
        t = {"id": "T-1", "title": "x", "tier": "medium", "touches": ["a"], "_body": "## What\n\nx\n"}
        base = brief_digest(t)
        for extra in ({"cod": "90"}, {"cod_why": "because"}, {"graded": "2026-11-17 abc"}, {"pin": "first"}):
            self.assertEqual(brief_digest({**t, **extra}), base)


class TestUnknownTier(unittest.TestCase):
    def test_sort_key_does_not_raise_and_valid_order_unchanged(self):
        from ergon.priority import sort_key
        from ergon.tasks import TIERS
        mk =TestPriority.mk
        base = mk({"id": "A", "tier": "hard"}, {"id": "B", "tier": "easy"}, {"id": "C"})
        want = sorted(base, key=lambda i: sort_key(base[i], base))
        for bad in ("Sonnet", None, ""):
            ts = mk({"id": "A", "tier": "hard"}, {"id": "B", "tier": "easy"}, {"id": "C"},
                    {"id": "X", "tier": bad})
            got = sorted(ts, key=lambda i: sort_key(ts[i], ts))
            self.assertEqual([i for i in got if i != "X"], want)
            self.assertEqual(sort_key(ts["X"], ts)[3], len(TIERS))


class TestPriorityOrder(Project):
    def setcod(self, tid, cod):
        f = self.task_file(tid)
        f.write_text(f.read_text().replace("\ntier:", f"\ncod: {cod}\ntier:", 1))

    def order(self, *cmd):
        out = self.ergon(*cmd).stdout
        return re.findall(r"(?:would run  |^  )(T-\d+)", out, flags=re.M)

    def test_next_puts_the_task_that_unblocks_others_first(self):
        self.ergon("new", "task", "Haiku loose", "--tier", "haiku")
        self.ergon("new", "task", "Sonnet root", "--tier", "sonnet")
        self.ergon("new", "task", "Dep one", "--tier", "opus")
        self.ergon("new", "task", "Dep two", "--tier", "opus")
        for i in (1, 2, 3, 4):
            stamp(self.task_file(f"T-00{i}"))
        for i in (3, 4):
            f = self.task_file(f"T-00{i}")
            f.write_text(re.sub(r"^depends:.*$", "depends: [T-002]", f.read_text(), flags=re.M))
        self.setcod("T-001", 10)  # medium beats easy only while cod < 25: (c+2*25)/3 > c
        self.setcod("T-002", 10)
        out = self.ergon("next").stdout
        self.assertEqual(self.order("next")[:2], ["T-002", "T-001"], out)
        self.assertIn("unblocks 2", out)
        self.assertIn("p=", out)

    def test_dry_run_uses_sort_key_order(self):
        self.ergon("new", "task", "Low", "--tier", "haiku")
        self.ergon("new", "task", "High", "--tier", "haiku")
        self.ergon("new", "task", "Middle", "--tier", "haiku")
        for i in (1, 2, 3):
            stamp(self.task_file(f"T-00{i}"))
        self.setcod("T-001", 10)
        self.setcod("T-002", 90)
        self.setcod("T-003", 50)
        self.assertEqual(self.order("dispatch", "--dry-run"), ["T-002", "T-003", "T-001"])

    def test_a_pin_left_in_an_open_task_doesnt_change_the_order_and_check_warns(self):
        for n, (cod, pin) in enumerate(((10, "first"), (90, "last"), (50, None)), 1):
            self.ergon("new", "task", f"Task {n}", "--tier", "haiku")
            f = self.task_file(f"T-00{n}")
            stamp(f)
            self.setcod(f"T-00{n}", cod)
            if pin:
                f.write_text(f.read_text().replace("\ntier:", f"\npin: {pin}\ntier:", 1))
        self.assertEqual(self.order("next"), ["T-002", "T-003", "T-001"])
        self.assertEqual(self.order("dispatch", "--dry-run"), ["T-002", "T-003", "T-001"])
        self.assertNotIn("pin", self.ergon("next").stdout)
        out = self.ergon("check").stdout
        self.assertEqual(re.findall(r"warning: (T-\d+): `pin:` is no longer read", out), ["T-001", "T-002"])

    def test_dry_run_survives_unknown_tier_task(self):
        self.ergon("new", "task", "Good", "--tier", "haiku")
        self.ergon("new", "task", "Bad", "--tier", "haiku")
        for i in (1, 2):
            stamp(self.task_file(f"T-00{i}"))
        f = self.task_file("T-002")
        f.write_text(f.read_text().replace("tier: easy", "tier: Sonnet", 1))
        r = self.ergon("dispatch", "--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr[-400:])
        self.assertIn("T-001", self.order("dispatch", "--dry-run"))
        self.assertIn("skipped  T-002  unknown worker tier 'Sonnet'", r.stdout)
        self.assertIn("['easy', 'medium', 'hard']", r.stdout)

    def test_ungraded_keeps_old_order_within_tier_and_cheaper_tiers_first(self):
        for title, tier in (("O", "hard"), ("S1", "medium"), ("H1", "easy"), ("S2", "medium"), ("H2", "easy")):
            self.ergon("new", "task", title, "--tier", tier)
        for i in range(1, 6):
            stamp(self.task_file(f"T-00{i}"))
        self.assertEqual(self.order("next"), ["T-003", "T-005", "T-002", "T-004", "T-001"])


class TestOrder(DispatchProject):
    """T-775: `order:` is a human's start order, read by priority.sort_key, never signed."""

    def setUp(self):
        super().setUp()
        self.human = clean_env(PATH=self.env["PATH"], ERGON_ASK_STDIN="1")

    def new(self, n, **cods):
        for i in range(1, n + 1):
            self.ergon("new", "task", f"Task {i}", "--tier", "haiku")
        for tid, cod in cods.items():
            f = self.task_file(tid.replace("_", "-"))
            f.write_text(f.read_text().replace("\ntier:", f"\ncod: {cod}\ntier:", 1))

    def approve(self, *ids):
        return self.ergon("approve", *ids, env=self.human, inp="y\n")

    def order_of(self, tid):
        m = re.search(r"^order: (.*)$", self.task_file(tid).read_text(), re.M)
        return m.group(1) if m else None

    def planned(self):
        return re.findall(r"would run  (T-\d+)", self.ergon("dispatch", "--dry-run").stdout)

    def started(self, *args):
        return re.findall(r"^\s+doing\s+(T-\d+)", self.ergon("dispatch", *args).stdout, flags=re.M)

    def stamp_all(self, n):
        for i in range(1, n + 1):
            stamp(self.task_file(f"T-00{i}"))

    def test_an_approved_batch_starts_in_the_order_typed(self):
        self.new(4, T_001=10, T_002=90, T_003=50, T_004=30)
        self.approve("T-003", "T-001", "T-004", "T-002")
        # the rows are written by approve, before dispatch lands the tasks
        rows = [r for r in history(self.root) if r["event"] == "ordered"]
        self.assertEqual([r["task"] for r in rows], ["T-003", "T-001", "T-004", "T-002"])
        self.assertEqual(self.started(), ["T-003", "T-001", "T-004", "T-002"])

    def test_one_task_sets_no_order(self):
        self.new(2)
        self.approve("T-002")
        self.assertIsNone(self.order_of("T-002"))

    def test_ordering_approved_tasks_keeps_their_approvals(self):
        self.new(3, T_001=10, T_002=50, T_003=90)
        self.approve("T-001", "T-002", "T-003")
        from ergon import tasks as T
        ids = ("T-001", "T-002", "T-003")
        before = {i: T.brief_digest(T.parse(self.task_file(i))) for i in ids}
        self.ergon("order", "T-003", "T-002", env=self.human)
        self.assertEqual(self.planned(), ["T-003", "T-002", "T-001"])
        self.assertEqual(before, {i: T.brief_digest(T.parse(self.task_file(i))) for i in ids})
        self.assertEqual(self.ergon("check", check=False).returncode, 0)

    def test_a_new_order_applies_to_the_next_task_dispatch_picks(self):
        # dispatch loads the tasks again at each pick (the scan's `state = _tasks.load` in dispatch.py)
        self.new(3, T_001=90, T_002=50, T_003=10)
        self.stamp_all(3)
        self.assertEqual(self.started("--max", "1"), ["T-001"])
        self.ergon("order", "T-003", env=self.human)
        self.assertEqual(self.started("--max", "1"), ["T-003"])

    def test_the_full_order(self):
        self.new(6, T_001=90, T_002=80, T_003=70, T_004=60, T_005=50, T_006=40)
        self.approve("T-005", "T-006")  # older batch
        self.approve("T-003", "T-004")  # newer batch
        stamp(self.task_file("T-001"))
        stamp(self.task_file("T-002"))
        self.assertEqual(self.planned(), ["T-005", "T-006", "T-003", "T-004", "T-001", "T-002"])
        self.ergon("order", "T-002", env=self.human)  # ahead of both batches
        self.ergon("order", "T-001", "--last", env=self.human)
        self.assertEqual(self.planned(), ["T-002", "T-005", "T-006", "T-003", "T-004", "T-001"])

    def test_the_score_order_sits_between_placed_and_last(self):
        self.new(4, T_001=90, T_002=80, T_003=70, T_004=60)
        self.stamp_all(4)
        self.ergon("order", "T-001", "--last", env=self.human)
        self.ergon("order", "T-004", env=self.human)
        self.assertEqual(self.planned(), ["T-004", "T-002", "T-003", "T-001"])
        self.assertEqual(self.order_of("T-001"), "last")

    def test_clear_returns_a_task_to_the_score_order(self):
        self.new(3, T_001=90, T_002=50, T_003=10)
        self.stamp_all(3)
        self.ergon("order", "T-003", env=self.human)
        self.assertEqual(self.planned(), ["T-003", "T-001", "T-002"])
        self.ergon("order", "T-003", "--clear", env=self.human)
        self.assertEqual(self.planned(), ["T-001", "T-002", "T-003"])
        self.assertIsNone(self.order_of("T-003"))

    def test_a_task_with_an_open_dependency_doesnt_hold_back_the_next(self):
        self.new(3, T_001=10, T_002=50, T_003=90)
        self.stamp_all(3)
        f = self.task_file("T-003")
        f.write_text(re.sub(r"^depends:.*$", "depends: [T-001]", f.read_text(), flags=re.M))
        self.ergon("order", "T-003", "T-002", env=self.human)
        self.assertEqual(self.planned(), ["T-002", "T-001"])

    def test_order_refuses_the_whole_command_for_a_closed_or_unknown_task(self):
        self.new(2)
        self.approve("T-001", "T-002")
        self.ergon("close", "T-002", "--as", "dropped", "--reason", "x", env=self.human, inp="y\n")
        for bad in ("T-002", "T-099"):
            r = self.ergon("order", "T-001", bad, "--last", env=self.human, check=False)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("nothing was ordered", r.stderr)
            self.assertNotEqual(self.order_of("T-001"), "last")

    def test_order_is_removed_on_land_and_close_and_kept_on_blocked(self):
        self.new(3)
        self.approve("T-001", "T-002", "T-003")
        self.assertEqual(self.order_of("T-001"), "0")
        self.env["FAKE_RESULT"] = "RESULT: blocked — nope"
        self.ergon("dispatch", "--ids", "T-001")
        self.assertEqual(self.status("T-001"), "blocked")
        self.assertEqual(self.order_of("T-001"), "0")
        del self.env["FAKE_RESULT"]
        self.ergon("dispatch", "--ids", "T-002")
        self.assertEqual(self.status("T-002"), "done")
        self.assertIsNone(self.order_of("T-002"))
        self.ergon("close", "T-003", "--as", "dropped", "--reason", "x", env=self.human, inp="y\n")
        self.assertIsNone(self.order_of("T-003"))

    def test_an_agent_cannot_change_the_order(self):
        self.new(2)
        self.approve("T-001", "T-002")
        agent = clean_env(PATH=self.env["PATH"], CLAUDECODE="1")
        r = self.ergon("order", "T-001", env=agent, check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("agent shell", r.stderr)
        r = self.ergon("set", "T-001", "order=last", env=agent, check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("ergon order", r.stderr)
        self.assertIn("human", self.guard("Bash", {"command": "ergon order T-001"}) or "")
        f = self.task_file("T-001")
        why = self.guard("Edit", {"file_path": str(f), "old_string": "order: 0", "new_string": "order: -5"})
        self.assertIn("`order:`", why or "")
