"""Tests for `ergon priority` (split from test_ergon.py, T-436); shared fixtures live in test_ergon.py.

Run: python3 tests/run_parallel.py (in parallel), or python3 -m unittest discover -s tests
"""
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_ergon import Project, stamp  # noqa: E402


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
            self.assertEqual(sort_key(ts["X"], ts)[1], len(TIERS))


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
