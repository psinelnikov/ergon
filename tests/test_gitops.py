"""Tests for `ergon gitops` (split from test_ergon.py, T-436); shared fixtures live in test_ergon.py.

Run: python3 tests/run_parallel.py (in parallel), or python3 -m unittest discover -s tests
"""
import fcntl
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_ergon import Project, approve_epic, sh  # noqa: E402
from ergon import config as _config, standing as _standing  # noqa: E402


class TestTidyWorktrees(Project):
    def wt(self, eid):
        path = self.root / ".ergon" / "worktrees" / eid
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
        epic = self.root / ".ergon" / "worktrees" / "E-001"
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


class TestGitSpawn(unittest.TestCase):
    """T-907: ergon starts git by its full path with close_fds=False, so Python uses posix_spawn.
    Invariants: the git found first on PATH runs, and git inherits no file of ergon's."""

    def fake_git(self, body):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        g = d / "git"
        g.write_text("#!/bin/sh\n" + body)
        g.chmod(0o755)
        return d

    def test_git_first_on_path_runs_by_full_path_without_close_fds(self):
        d = self.fake_git("echo fake\n")
        with mock.patch.dict(os.environ, PATH=f"{d}{os.pathsep}{os.environ['PATH']}"):
            self.assertEqual(_config.git_bin(), str(d / "git"))
            with mock.patch("subprocess.run", wraps=subprocess.run) as run:
                r = _config.git_run(["x"], capture_output=True, text=True)
            self.assertEqual(r.stdout.strip(), "fake")
            argv, kw = run.call_args.args[0], run.call_args.kwargs
            self.assertEqual(argv[0], str(d / "git"))
            self.assertIs(kw["close_fds"], False)

    def open_fds_seen_by_git(self):
        # `ls /dev/fd` lists the descriptors the fake git has, besides its own listing one.
        d = self.fake_git("ls /dev/fd\n")
        with mock.patch.dict(os.environ, PATH=f"{d}{os.pathsep}{os.environ['PATH']}"):
            return set(_config.git_run(["x"], capture_output=True, text=True).stdout.split())

    def test_git_inherits_no_open_file_of_ours(self):
        base = self.open_fds_seen_by_git()
        with tempfile.TemporaryFile() as lock, open(os.devnull) as other:
            fcntl.flock(lock, fcntl.LOCK_EX)
            seen = self.open_fds_seen_by_git()
            self.assertEqual(seen, base)
            self.assertNotIn(str(lock.fileno()), seen - base)
            self.assertNotIn(str(other.fileno()), seen - base)

    def test_supervisor_does_not_pass_standing_lock_to_git(self):
        # The launcher passes the lock with pass_fds, which makes it inheritable in the supervisor.
        base = self.open_fds_seen_by_git()
        with tempfile.TemporaryDirectory() as td:
            lock = Path(td) / "standing.lock"
            fd = os.open(lock, os.O_RDWR | os.O_CREAT)
            self.addCleanup(os.close, fd)
            os.set_inheritable(fd, True)
            args = types.SimpleNamespace(standing_lock_fd=fd)
            with mock.patch.object(_standing, "standing_lock_path", return_value=lock), \
                    mock.patch.object(_standing._gates, "in_agent_shell", return_value=False), \
                    mock.patch.object(_standing.signal, "signal", side_effect=StopIteration), \
                    mock.patch.object(_config, "STANDING", {"interval": 1}):
                with self.assertRaises(StopIteration):
                    _standing.standing_supervise(args)
            self.assertFalse(os.get_inheritable(fd))
            self.assertEqual(self.open_fds_seen_by_git(), base)
