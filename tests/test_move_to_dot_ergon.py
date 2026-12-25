"""scripts/move_to_dot_ergon.py (T-919), run as a person runs it. The old layout is written here by
hand, not by `ergon init`, because the script must outlive ergon's support for that layout."""
import fcntl
import importlib.util
import json
import os
import shlex
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_ergon import clean_env, git_init, sh  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "move_to_dot_ergon.py"
CONFIG = """\
# Our ergon config: keep this comment.
trunk = "main"
state = "tasks"                 # where "tasks/items" live
worktrees = '.claude/worktrees'
concepts = "concepts.toml"
worker_rules = "docs/WORKER.md"
policies = "tasks/policies.md"
log = "TODO.md"
# retired = "tasks/retired.txt"

[gates]
runtime = "make test"  # not "tasks/x"
protect = [
  "docs/WORKER.md",   # the rules
  "Makefile",
]

[obsidian]
tag = "tasks"

[[companion]]
name = "org/product"
path = ".product/src"
"""
MOVED_LINES = {
    'state = "tasks"                 # where "tasks/items" live':
        'state = ".ergon/tasks"                 # where "tasks/items" live',
    "worktrees = '.claude/worktrees'": "worktrees = '.ergon/worktrees'",
    'concepts = "concepts.toml"': 'concepts = ".ergon/concepts.toml"',
    'worker_rules = "docs/WORKER.md"': 'worker_rules = ".ergon/WORKER.md"',
    'policies = "tasks/policies.md"': 'policies = ".ergon/tasks/policies.md"',
    '  "docs/WORKER.md",   # the rules': '  ".ergon/WORKER.md",   # the rules',
}
IGNORE = "*.pyc\n# state\ntasks/items/\ntasks/epics/\ntasks/runs/\n.claude/worktrees/\n.product/\n"
HISTORY = b'{"at": "2026-01-01", "event": "approved", "task": "T-001"}\n{"torn row\xff\r\n{"event": "x"}'
TASK = "---\nid: {id}\nstatus: {status}\n{extra}---\n\n## What\n\nWork.\n"


def tree(root):
    """Every path below root, .git included, with a file's bytes or a link's target."""
    out = {}
    for path in sorted(root.rglob("*")):
        out[path.relative_to(root).as_posix()] = (os.readlink(path) if path.is_symlink() else
                                                  path.read_bytes() if path.is_file() else None)
    return out


@unittest.skipIf(sys.version_info < (3, 11), "the script needs tomllib")
class TestMove(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "my proj"
        self.env = clean_env()
        git_init(self.root)
        self.write({
            ".ergon.toml": CONFIG, ".gitignore": IGNORE, "concepts.toml": "# map\n", "docs/WORKER.md": "rules\n",
            "docs/other.md": "other\n", "tasks/seed.jsonl": "{}\n", "tests/harden/T-009.patch": "patch\n",
            ".ergon/approvers": "me ssh-ed25519 AAAA\n", ".claude/agents/task-easy.md": "ours\n",
            ".claude/agents/reviewer.md": "not ergon's\n"})
        self.git("add", "-A")
        self.git("commit", "-qm", "adopt ergon")
        self.write({
            "tasks/items/T-001-a.md": TASK.format(id="T-001", status="blocked", extra=""),
            "tasks/epics/E-001-x/EPIC.md": TASK.format(id="E-001", status="open", extra=""),
            "tasks/epics/E-001-x/T-002-b.md": TASK.format(id="T-002", status="ready", extra=""),
            "tasks/items/.lock": "", "tasks/approvals/T-001.sig": "signed\n", "tasks/policies.md": "policy\n",
            "tasks/runs/T-001.json": "{}\n", "tasks/runs/history.jsonl": HISTORY})
        git_init(self.root / ".product/src")

    def write(self, files):
        for name, text in files.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text if isinstance(text, bytes) else text.encode())

    def git(self, *args, cwd="."):
        return sh("git", *args, cwd=self.root / cwd, env=self.env).stdout

    def script(self, *args, project=None, check=True, **env):
        return sh(sys.executable, str(SCRIPT), str(project or self.root), *args, cwd=self.root.parent,
                  env={**self.env, **env}, check=check)

    def add_worktrees(self):
        """T-001: dirty, with an unmerged commit and a nested worktree of the companion. T-002: clean."""
        for tid in ("T-001", "T-002"):
            self.git("worktree", "add", "-q", "-b", f"task/{tid}", f".claude/worktrees/{tid}")
        wt = ".claude/worktrees/T-001"
        self.write({f"{wt}/work.txt": "unmerged\n"})
        self.git("add", "work.txt", cwd=wt)
        self.git("commit", "-qm", "work", cwd=wt)
        self.write({f"{wt}/work.txt": "dirty\n", f"{wt}/new.txt": "untracked\n"})
        self.git("worktree", "add", "-q", "-b", "task/T-001", str(self.root / wt / ".product/src"), cwd=".product/src")

    def listed(self, cwd="."):
        """{path: (commit, branch)} of `git worktree list`, and no entry is prunable."""
        text = self.git("worktree", "list", "--porcelain", cwd=cwd)
        self.assertNotIn("prunable", text)
        rows = [dict(line.partition(" ")[::2] for line in block.splitlines()) for block in text.strip().split("\n\n")]
        return {os.path.relpath(r["worktree"], self.root): (r["HEAD"], r["branch"]) for r in rows}

    def commit(self, out):
        """Run the commit command that the script printed."""
        command = next(line for line in out.splitlines() if " commit -m " in line)
        self.assertNotRegex(command, r"\b[TE]-\d{3,}\b")
        sh("sh", "-c", command, cwd=self.root.parent, env=self.env)
        return command

    def refused(self, *why, project=None, **env):
        before = tree(self.root)
        for args in ((), ("--write",)):
            r = self.script(*args, project=project, check=False, **env)
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
            for x in ("refused",) + why:
                self.assertIn(x, r.stderr)
            self.assertEqual(tree(self.root), before)

    # ---------- the move ----------

    def test_plan_names_each_move_and_changes_nothing(self):
        self.add_worktrees()
        before = tree(self.root)
        out = self.script().stdout
        self.assertEqual(tree(self.root), before)
        for old, new in ((".ergon.toml", ".ergon/config.toml"), ("tasks", ".ergon/tasks"),
                         ("concepts.toml", ".ergon/concepts.toml"), ("tests/harden", ".ergon/repros"),
                         ("docs/WORKER.md", ".ergon/WORKER.md"),
                         (".claude/agents/task-easy.md", ".ergon/agents/task-easy.md"),
                         (".claude/worktrees/T-001", ".ergon/worktrees/T-001"),
                         (".claude/worktrees/T-002", ".ergon/worktrees/T-002")):
            self.assertIn(f": {old} -> {new}\n", out)
        self.assertIn("worktree repair: .ergon/worktrees/T-001/.product/src", out)
        self.assertIn("--write", out)

    def test_project_arrives_whole(self):
        self.add_worktrees()
        self.write({".claude/worktrees/notes/plain.txt": "not a worktree\n"})
        before, listed = tree(self.root), self.listed()
        self.script("--write")
        after = tree(self.root)

        def new(path):
            for a, b in (("tasks", ".ergon/tasks"), (".claude/worktrees", ".ergon/worktrees"),
                         ("tests/harden", ".ergon/repros"), ("concepts.toml", ".ergon/concepts.toml"),
                         ("docs/WORKER.md", ".ergon/WORKER.md"), (".ergon.toml", ".ergon/config.toml"),
                         (".claude/agents/task-easy.md", ".ergon/agents/task-easy.md")):
                if path == a or path.startswith(a + "/"):
                    return b + path[len(a):]
            return path
        edited = {".ergon.toml", ".gitignore"}
        for path, data in before.items():  # every file, in the worktrees too, with its bytes
            if data is not None and path not in edited and path.split("/")[0] != ".git" and ".git/" not in path:
                self.assertEqual(after.get(new(path)), data, path)
                if new(path) != path:
                    self.assertNotIn(path, after)
        for gone in ("tasks", ".claude/worktrees", "tests", ".ergon.toml", "concepts.toml"):
            self.assertNotIn(gone, after)
        self.assertEqual(after[".ergon/tasks/runs/history.jsonl"], HISTORY)
        self.assertEqual(self.listed(), {new(p): v for p, v in listed.items()})
        wt = ".ergon/worktrees/T-001"
        self.assertEqual(self.git("status", "--porcelain", cwd=wt).splitlines()[0], " M work.txt")
        self.assertEqual(self.git("log", "-1", "--format=%s", "task/T-001").strip(), "work")

    def test_nested_companion_worktree_keeps_its_links(self):
        self.add_worktrees()
        self.script("--write")
        nested = ".ergon/worktrees/T-001/.product/src"
        self.assertEqual(set(self.listed(cwd=".product/src")), {".product/src", nested})
        self.assertEqual(self.git("branch", "--show-current", cwd=nested).strip(), "task/T-001")
        self.assertEqual(self.git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=nested).strip(),
                         str(self.root / ".product/src/.git"))

    def test_worktree_whose_index_lists_a_nested_repo(self):
        """`git worktree move` refuses such a worktree, so it moves by rename and repair."""
        git_init(self.root / "sub")
        self.git("-c", "advice.addEmbeddedRepo=false", "add", "sub")
        self.git("commit", "-qm", "nest a repo")
        self.git("worktree", "add", "-q", "-b", "task/T-003", ".claude/worktrees/T-003")
        self.git("worktree", "add", "-q", "-b", "task/T-003", str(self.root / ".claude/worktrees/T-003/sub"), cwd="sub")
        self.script("--write")
        self.assertIn(".ergon/worktrees/T-003", self.listed())
        self.assertIn(".ergon/worktrees/T-003/sub", self.listed(cwd="sub"))
        self.assertEqual(self.git("status", "--porcelain", cwd=".ergon/worktrees/T-003"), "")

    def test_config_keeps_every_other_line(self):
        self.script("--write")
        want = [MOVED_LINES.get(line, line) for line in CONFIG.splitlines()]
        self.assertEqual((self.root / ".ergon/config.toml").read_text().splitlines(), want)
        self.assertEqual((self.root / ".gitignore").read_text(),
                         IGNORE.replace("tasks/", ".ergon/tasks/").replace(".claude/worktrees/", ".ergon/worktrees/"))

    def test_defaults_and_custom_paths(self):
        """No line for a default path, a path in .ergon/ that stays, and a rule from .git/info/exclude."""
        self.write({".ergon.toml": 'worktrees = ".ergon/wt"\nretired = ".ergon/retired.txt"\nverify = "ls tasks/seed.jsonl"\n',
                    ".gitignore": "*.pyc", ".git/info/exclude": "tasks/items/\ntasks/approvals/\n.ergon/wt/\n"})
        self.git("commit", "-qam", "other config")
        config = (self.root / ".ergon.toml").read_text()
        self.git("worktree", "add", "-q", "-b", "task/T-001", ".ergon/wt/T-001")
        out = self.script("--write").stdout
        self.assertEqual((self.root / ".ergon/config.toml").read_text(), config)
        self.assertIn('still names tasks. Check it by hand: verify = "ls tasks/seed.jsonl"', out)
        self.assertIn(".ergon/wt/T-001", self.listed())
        self.assertEqual((self.root / ".gitignore").read_text(),
                         "*.pyc\n.ergon/tasks/approvals/\n.ergon/tasks/items/\n")

    def test_commit_shows_renames_and_leaves_other_work_out(self):
        git_init(self.root / "sub")
        self.git("-c", "advice.addEmbeddedRepo=false", "add", "sub")
        self.git("commit", "-qm", "nest a repo")
        self.write({"sub/README.md": "changed\n", "docs/other.md": "staged\n", "scratch.txt": "mine\n"})
        self.git("add", "docs/other.md")
        out = self.script("--write").stdout
        for left in ("scratch.txt", "docs/other.md", " M sub"):
            self.assertIn(left, out)
        self.commit(out)
        rows = [r.split("\t") for r in self.git("show", "--format=", "--name-status", "-M").splitlines()]
        self.assertEqual({(r[0][0], *r[1:]) for r in rows}, {
            ("R", ".ergon.toml", ".ergon/config.toml"), ("R", "concepts.toml", ".ergon/concepts.toml"),
            ("R", "docs/WORKER.md", ".ergon/WORKER.md"), ("R", "tasks/seed.jsonl", ".ergon/tasks/seed.jsonl"),
            ("R", "tests/harden/T-009.patch", ".ergon/repros/T-009.patch"),
            ("R", ".claude/agents/task-easy.md", ".ergon/agents/task-easy.md"), ("M", ".gitignore")})
        status = self.git("status", "--porcelain").splitlines()
        for left in ("M  docs/other.md", " M sub", "?? scratch.txt", "?? .ergon/tasks/approvals/"):
            self.assertIn(left, status)

    def test_new_gitignore_is_in_the_commit(self):
        self.git("rm", "-q", ".gitignore")
        self.git("commit", "-qm", "no ignore file")
        self.write({".git/info/exclude": "tasks/items/\n"})
        self.commit(self.script("--write").stdout)
        self.assertEqual(self.git("show", "HEAD:.gitignore"), ".ergon/tasks/items/\n")

    def test_already_moved(self):
        self.script("--write")
        before = tree(self.root)
        for args in ((), ("--write",)):
            self.assertIn("has already moved", self.script(*args).stdout)
        self.assertEqual(tree(self.root), before)

    def test_a_failed_step_undoes_the_ones_before(self):
        self.add_worktrees()
        before, listed = tree(self.root), (self.listed(), self.listed(cwd=".product/src"))
        spec = importlib.util.spec_from_file_location("move_to_dot_ergon", SCRIPT)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        p = m.make_plan(self.root)
        self.addCleanup(lambda: [f.close() for f in p.held])
        self.assertEqual(p.problems, [])
        p.ignore = None
        p.config = "\udcff"  # it cannot be encoded, so the last write fails after every move
        with self.assertRaises(SystemExit), open(os.devnull, "w") as null:
            sys.stderr, err = null, sys.stderr
            try:
                m.do(p)
            finally:
                sys.stderr = err
        files = lambda t: {k: v for k, v in t.items() if v is not None and ".git" not in k.split("/")}
        self.assertEqual(files(tree(self.root)), files(before))
        self.assertEqual((self.listed(), self.listed(cwd=".product/src")), listed)
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "")

    # ---------- the refusals ----------

    def test_refuses_in_an_agent_shell(self):
        for var in ("CLAUDECODE", "AI_AGENT"):
            self.refused("agent shell", **{var: "1"})

    def test_refuses_outside_a_main_checkout(self):
        self.add_worktrees()
        for path in (".claude/worktrees/T-002", "docs"):
            self.refused("not a main checkout", project=self.root / path)
        self.refused("not a main checkout", project=self.root.parent)
        self.refused("not an ergon project", project=self.root / ".product/src")

    def test_refuses_uncommitted_changes_in_what_it_moves_or_edits(self):
        for path in (".ergon.toml", ".gitignore", "docs/WORKER.md", "tasks/seed.jsonl"):
            with self.subTest(path):
                text = (self.root / path).read_text()
                self.write({path: text + "# more\n"})
                self.refused(f"{path} has uncommitted changes")
                self.git("add", path)
                self.refused(f"{path} has uncommitted changes")
                self.git("reset", "-q", "--hard")

    def test_refuses_a_task_in_flight(self):
        for status, extra, why in (("doing", "", "is at status doing"), ("review", "", "is at status review"),
                                   ("blocked", "limited: 2026-01-01T00:00:00Z worker\n", "is parked"),
                                   ("blocked", "asking: yes\n", "is parked")):
            with self.subTest(why + extra):
                self.write({"tasks/epics/E-001-x/T-002-b.md": TASK.format(id="T-002", status=status, extra=extra)})
                self.refused(f"T-002 {why}")
        self.write({"tasks/epics/E-001-x/T-002-b.md": TASK.format(id="T-002", status="ready", extra=""),
                    "tasks/runs/history.jsonl": '{"event": "offline", "task": "T-002"}\n'})
        self.refused("T-002 is parked")

    def test_refuses_while_dispatch_runs(self):
        self.write({"tasks/runs/dispatch/standing.lock": "", "tasks/runs/workers/T-002": ""})
        for path, why in (("tasks/runs/dispatch/standing.lock", "standing dispatch is running"),
                          ("tasks/runs/workers/T-002", "a worker is running on T-002"),
                          ("tasks/items/.lock", "state lock")):
            with self.subTest(path), open(self.root / path, "a") as f:
                fcntl.flock(f, fcntl.LOCK_EX)
                self.refused(why)
        status = "tasks/runs/dispatch/status.json"
        self.write({status: json.dumps({"state": "running", "pid": os.getpid()})})
        self.refused("dispatch is running")
        self.write({status: json.dumps({"state": "stopped", "pid": os.getpid()}),
                    "tasks/runs/dispatch/procs/1.json": json.dumps({"pgid": os.getpgrp()})})
        self.refused("a process that dispatch started")

    def test_refuses_a_target_that_exists(self):
        self.add_worktrees()
        for path in (".ergon/config.toml", ".ergon/tasks/x", ".ergon/worktrees/T-001/x", ".ergon/agents/task-easy.md"):
            with self.subTest(path):
                self.write({path: "here first\n"})
                self.refused("already exists")
                (self.root / path).unlink()
                if path.endswith("/x"):
                    (self.root / path).parent.rmdir()

    def test_refuses_shared_mode(self):
        self.write({".ergon.toml": CONFIG + '\n[shared]\nremote = "origin"\n'})
        self.git("commit", "-qam", "share")
        self.refused("[shared]")

    def test_refuses_what_it_cannot_move_safely(self):
        self.add_worktrees()
        self.git("worktree", "lock", ".claude/worktrees/T-002")
        self.refused("T-002 is locked")
        self.git("worktree", "unlock", ".claude/worktrees/T-002")
        cases = ((CONFIG.replace('"docs/WORKER.md"\n', '"../WORKER.md"\n'), "not a path inside the project"),
                 (CONFIG.replace('state = "tasks"', 'state = """tasks"""'), "cannot edit .ergon.toml safely"),
                 (CONFIG.replace('log = "TODO.md"', 'retired = "tasks/../lists/WORKER.md"'), "two files must move"),
                 (CONFIG.replace('state = "tasks"', 'state = "tests/harden/state"'), "inside another folder that moves"),
                 (CONFIG.replace('".product/src"', '"tasks/src"'), "the nested repo tasks/src is inside a folder"),
                 ("state = \n", ".ergon.toml does not parse"))
        git_init(self.root / "tasks/src")
        (self.root / "tasks/src").rename(self.root / "tasks/runs/src")  # out of the way until its case
        self.write({"lists/WORKER.md": "same name\n"})
        for config, why in cases:
            with self.subTest(why):
                self.write({".ergon.toml": config})
                self.git("commit", "-qam", "config")
                if "tasks/src" in why:
                    (self.root / "tasks/runs/src").rename(self.root / "tasks/src")
                self.refused(why)

    def test_refuses_a_git_state_it_cannot_carry(self):
        self.add_worktrees()
        (self.root / ".git/worktrees/T-002/modules/lib").mkdir(parents=True)
        self.refused("T-002 has submodules")
        (self.root / ".git/worktrees/T-002/modules/lib").rmdir()
        self.write({".git/MERGE_HEAD": self.git("rev-parse", "HEAD")})
        self.refused("a merge is in progress")
        (self.root / ".git/MERGE_HEAD").unlink()
        (self.root / ".claude/agents/task-hard.md").symlink_to("reviewer.md")
        self.refused("task-hard.md is a symlink")
        (self.root / ".claude/agents/task-hard.md").unlink()
        self.write({".git/info/exclude": "config.toml\n"})
        self.refused("git ignores .ergon/config.toml")

    def test_notes_what_a_person_must_do(self):
        self.write({".ergon.toml": CONFIG + '\n[signing]\napprovers = "keys/approvers"\n'})
        self.git("commit", "-qam", "sign")
        self.git("switch", "-qc", "side")
        out = self.script().stdout
        self.assertIn("approvers = 'keys/approvers' is outside .ergon/", out)
        self.assertIn("on side, not on the trunk main", out)


class TestScript(unittest.TestCase):
    def test_knows_every_agent(self):
        text = SCRIPT.read_text()
        for path in (ROOT / "agents").glob("*.md"):
            self.assertIn(f'"{path.stem}"', text)

    def test_docs_give_the_order(self):
        text = (ROOT / "docs" / "install.md").read_text()
        text = text[text.index("## Move a project into `.ergon/`"):]
        steps = [text.index(x) for x in ("Update the ergon plugin", "move_to_dot_ergon.py ~/code/my-project --write",
                                         "Commit", "Start dispatch")]
        self.assertEqual(steps, sorted(steps))


if __name__ == "__main__":
    unittest.main()
