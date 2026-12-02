"""Tests for `ergon config` (split from test_ergon.py, T-436); shared fixtures live in test_ergon.py.

Run: python3 tests/run_parallel.py (in parallel), or python3 -m unittest discover -s tests
"""
import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import ergon  # noqa: E402
from test_ergon import ERGON, Project, clean_env, git_init, sh  # noqa: E402


class TestConfig(unittest.TestCase):
    def test_mini_toml_matches_tomllib(self):
        text = ergon.CONFIG_TEMPLATE.replace("# [[companion]]", "[[companion]]")
        text = re.sub(r"^# (name|path|trunk|forbid_tracker_ids|policy|map|log) ", r"\1 ", text, flags=re.M)
        text += 'tags = ["a", \'b\',]\n'
        mini = ergon.mini_toml(text)
        self.assertEqual(mini["companion"][0]["path"], ".product/src")
        self.assertIs(mini["companion"][0]["forbid_tracker_ids"], True)
        self.assertEqual(mini["companion"][0]["tags"], ["a", "b"])
        self.assertEqual(mini["trunk"], "main")
        try:
            import tomllib
        except ModuleNotFoundError:
            return
        self.assertEqual(mini, tomllib.loads(text))


class TestProtect(Project):
    config = """
        [[protect]]
        touches = ["server/auth/**", "prod-db"]
        min_tier = "opus"
        note = "keys"
    """

    def test_protect(self):
        self.ergon("new", "task", "A", "--tier", "sonnet", "--touches", "server/auth/login.py")
        self.ergon("new", "task", "B", "--tier", "opus", "--touches", "server/auth")
        self.ergon("new", "task", "C", "--tier", "haiku", "--touches", "prod-db")
        self.ergon("new", "task", "D", "--tier", "sonnet", "--touches", "web/app.py")
        r = self.ergon("check", check=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("T-001: touches server/auth/login.py (protect server/auth/**) needs tier opus+", r.stdout)
        self.assertIn("T-003", r.stdout)
        self.assertNotIn("T-002", r.stdout)
        self.assertNotIn("T-004", r.stdout)
        for tid in ("T-001", "T-003"):
            f = self.task_file(tid)
            f.write_text(f.read_text().replace("status: proposed", "status: dropped"))
        self.ergon("check")


class TestConfigOnABranch(unittest.TestCase):
    def test_worktree_config_before_it_merges(self):
        """Adopting ergon on a branch: the config exists only in that worktree, state is shared."""
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve() / "proj"
            git_init(root)
            wt = Path(d).resolve() / "wt"
            sh("git", "worktree", "add", "-q", "-b", "adopt", str(wt), cwd=root)
            (wt / ".ergon.toml").write_text('state = "work"\n')
            env = clean_env()
            r = sh(sys.executable, str(ERGON), "new", "task", "Hi", "--tier", "haiku", cwd=wt, env=env)
            self.assertIn("work/items/T-001", r.stdout)
            self.assertTrue((root / "work" / "items").is_dir())  # state lives in the main checkout
            r = sh(sys.executable, str(ERGON), "check", cwd=root, env=env, check=False)
            self.assertIn("ergon init", r.stderr)  # main checkout has no config yet
