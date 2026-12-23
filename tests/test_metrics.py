"""The reviewer stats count the diff reviewer's rows only, not human-command verifications."""
import tempfile
import unittest
from pathlib import Path

import test_ergon  # noqa: F401 - puts the repo on sys.path
from ergon import history, metrics
from ergon import review as _review


def row(event, at, **kw):
    return {"event": event, "task": "T-001", "tier": "medium", "at": f"2026-12-0{at}T10:00:00", **kw}


REVIEWER = [row("approved", 1, by="ann"),
            row("review", 2, verdict="fail"),
            row("review", 3, verdict="pass"),
            row("landed", 5)]
# a failed and a passed verification of a human task's commands
VERIFY = [row("review", 4, kind=_review.VERIFY_KIND, verdict="fail"),
          row("review", 4, kind=_review.VERIFY_KIND, verdict="pass")]
ROWS = REVIEWER[:3] + VERIFY + REVIEWER[3:]


class TestHumanCommandRows(unittest.TestCase):
    def compute(self, rows):
        with tempfile.TemporaryDirectory() as d:
            return metrics.compute({}, rows, Path(d) / "nothing")

    def test_veto_and_fix_tables(self):
        got, want = self.compute(ROWS), self.compute(REVIEWER)
        for key in want:
            if key in ("stats", "use"):  # spend: a verification costs money too
                continue
            self.assertEqual(got[key], want[key], key)
        self.assertIn([1, 2], [list(v) for v in got["veto"].values()])

    def test_catches(self):
        self.assertEqual(history.catches(ROWS), history.catches(REVIEWER))
        self.assertEqual(history.catches(VERIFY)["totals"], {})

    def test_approver_fails(self):
        got = history.approver_signals({}, ROWS)
        self.assertEqual(got, history.approver_signals({}, REVIEWER))
        self.assertEqual(got["ann"]["fails"], 1)


if __name__ == "__main__":
    unittest.main()
