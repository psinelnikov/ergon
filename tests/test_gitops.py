"""Tests for `ergon gitops` (split from test_ergon.py, T-436); shared fixtures live in test_ergon.py.

Run: python3 tests/run_parallel.py (in parallel), or python3 -m unittest discover -s tests
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_ergon import Project, approve_epic, sh  # noqa: E402


class TestTidyWorktrees(Project):
    def wt(self, eid):
        path = self.root / ".claude" / "worktrees" / eid
        sh("git", "worktree", "add", "-q", "--detach", str(path), "main", cwd=self.root)
        return path

    def test_removes_clean_closed_epic_worktree(self):
        path = self.wt("E-009")
        out = self.ergon("tidy").stdout
        self.assertIn(f"removed {path}", out)
        self.assertFalse(path.exists())

    def test_keeps_dirty_and_the_one_the_shell_is_in(self):
        a, b = self.wt("E-008"), self.wt("E-009")
        (a / "scratch.txt").write_text("mine\n")  # untracked
        out = self.ergon("tidy", cwd=b).stdout
        self.assertTrue(a.exists())
        self.assertIn(f"kept {a}: it has uncommitted or untracked changes", out)
        self.assertTrue(b.exists())
        self.assertIn(f"kept {b}: the current shell is inside it", out)

    def test_never_touches_open_epic_or_task_worktrees(self):
        self.ergon("new", "epic", "Big thing")
        approve_epic(self)
        self.ergon("start", "E-001")
        epic = self.root / ".claude" / "worktrees" / "E-001"
        self.assertTrue(epic.is_dir())
        sh("git", "switch", "-q", "--detach", cwd=epic)  # detached, clean, but its epic is open
        task = self.wt("T-005")
        out = self.ergon("tidy").stdout
        self.assertTrue(epic.exists())
        self.assertTrue(task.exists())
        self.assertNotIn("removed", out)


class TestMergeIntoUnderWayMerge(Project):
    def test_never_aborts_a_merge_the_person_has_under_way(self):
        from ergon import gitops
        r = self.root
        g = lambda *a, **k: sh("git", *a, cwd=r, **k)
        (r / "f.txt").write_text("base\n")
        g("add", "f.txt"); g("commit", "-qm", "f")
        for b, text in (("other", "theirs\n"), ("task/T-001", None)):
            g("switch", "-q", "-c", b, "main")
            (r / ("f.txt" if text else "g.txt")).write_text(text or "g\n")
            g("commit", "-qam", b) if text else (g("add", "g.txt"), g("commit", "-qm", b))
        g("switch", "-q", "main")
        (r / "f.txt").write_text("ours\n")
        g("commit", "-qam", "main edit")
        self.assertTrue(g("merge", "other", check=False).returncode)  # stops on the conflict
        (r / "f.txt").write_text("resolved by hand\n")
        g("add", "f.txt")
        self.assertTrue(gitops.merging(r))
        with self.assertRaises(gitops.GitError) as cm:
            gitops.merge_into("main", "task/T-001", "land", repo=r)
        self.assertIn("merge is under way", str(cm.exception))
        self.assertTrue(gitops.merging(r))
        self.assertEqual((r / "f.txt").read_text(), "resolved by hand\n")
        self.assertEqual(g("diff", "--cached", "--name-only").stdout.split(), ["f.txt"])
