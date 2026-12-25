"""T-918: `.ergon/` is the only layout. Ergon refuses a project, or a trunk, that has only the old config, and a
path setting that leaves `.ergon/`. The signing date and the logs of old history rows survive the move."""
import json
import os
import shlex
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from test_concepts import configure  # noqa: E402
from test_ergon import ERGON, Project, clean_env, git_init, sh, stamp, write_config  # noqa: E402
from test_shared import Shared  # noqa: E402

from ergon import config, diagnose, fix_rounds, gitops, history, repro, serve  # noqa: E402

NEW, OLD = config.CONFIG_FILE, config.OLD_CONFIG_FILE
SCRIPT = "scripts/move_to_dot_ergon.py"


def files(root):
    """{path: bytes} of every file under root, .git left out."""
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*"))
            if p.is_file() and p.relative_to(root).parts[0] != ".git"}


def move(root, a, b, msg=None):
    """`git mv` of the config from a to b, committed with `msg` when given."""
    (root / b).parent.mkdir(exist_ok=True)
    sh("git", "mv", a, b, cwd=root)
    if msg:
        sh("git", "commit", "-qm", msg, cwd=root)


class TestInit(unittest.TestCase):
    def test_a_new_project_keeps_everything_in_dot_ergon(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            root, home = Path(d).resolve() / "proj", Path(d).resolve() / "home"
            git_init(root)
            home.mkdir()
            before = set(os.listdir(root))
            # no harness is on this PATH or in this home, so init wires none
            env = clean_env(HOME=str(home), PATH="/usr/bin:/bin")
            sh(sys.executable, str(ERGON), "init", cwd=root, env=env)
            self.assertEqual(set(os.listdir(root)) - before, {".ergon", ".gitignore"})
            self.assertEqual(set(os.listdir(root / ".ergon")), {"config.toml", "tasks"})
            self.assertEqual(sh("git", "check-ignore", "-q", NEW, cwd=root, check=False).returncode, 1)
            self.assertIn(f"?? {NEW}", sh("git", "status", "--porcelain", "-uall", cwd=root).stdout)
            for path in (".ergon/tasks/items/x", ".ergon/tasks/epics/x", ".ergon/tasks/runs/x", ".ergon/worktrees/x"):
                self.assertEqual(sh("git", "check-ignore", "-q", path, cwd=root, check=False).returncode, 0, path)


class TestOldLayout(Project):
    """A project whose main checkout has only the old config. T-001 is approved, so only the layout can refuse."""

    def setUp(self):
        super().setUp()
        self.ergon("init", "--hooks")  # the commit-msg hook, as git runs it
        self.ergon("new", "task", "Fix it", "--tier", "haiku")
        stamp(self.task_file("T-001"))
        move(self.root, NEW, OLD, "back to the old layout")

    def test_every_command_refuses_names_the_script_and_writes_nothing(self):
        before = files(self.root)
        for args in ((), ("board",), ("next",), ("review",), ("check",), ("show", "T-001"), ("new", "task", "Two"),
                     ("set", "T-001", "status=doing"), ("approve", "T-001"), ("dispatch", "--dry-run"),
                     ("dispatch", "--status"), ("rules",), ("stats",), ("audit",), ("prep", "--dry-run"), ("sync",),
                     ("serve", "--port", "0"), ("init",), ("init", "--unsigned"), ("init", "--hooks")):
            with self.subTest(args=args):
                r = self.ergon(*args, check=False)
                self.assertNotEqual(r.returncode, 0, r.stdout)
                self.assertIn(f"{self.root} has {OLD} but no {NEW}", r.stderr)
                self.assertIn(f"python3 {SCRIPT} {self.root}", r.stderr)
        self.assertEqual(files(self.root), before)

    def test_an_agents_pinned_commands_refuse_too(self):
        r = self.ergon("new", "task", "Two", env=dict(self.env, CLAUDECODE="1"), check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(SCRIPT, r.stderr)

    def test_the_guard_refuses_every_call(self):
        for extra in ((), ("--worker",), ("--read-only",)):
            for tool, inp in (("Bash", {"command": "ls"}), ("Write", {"file_path": str(self.root / "new.txt"), "content": "x"})):
                with self.subTest(extra=extra, tool=tool):
                    why = self.guard(tool, inp, *extra)
                    self.assertIn("so it refuses the call", why or "")
                    self.assertIn(SCRIPT, why)

    def test_the_stop_hook_prints_the_reason_once(self):
        event = {"cwd": str(self.root)}
        out = json.loads(self.ergon("hook", "stop", inp=json.dumps(event)).stdout)
        self.assertEqual(out["decision"], "block")
        self.assertIn(SCRIPT, out["reason"])
        again = self.ergon("hook", "stop", inp=json.dumps(dict(event, stop_hook_active=True)))
        self.assertEqual(again.stdout, "")  # it never holds the agent a second time

    def commit(self, *args):
        return sh("git", "commit", "--allow-empty", *args, cwd=self.root, env=self.env, check=False)

    def test_the_commit_hook_refuses_only_a_message_that_cites_a_task(self):
        r = self.commit("-qm", "Fix it (T-001)")
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("It cites T-001", r.stderr)
        self.assertIn(SCRIPT, r.stderr)
        self.assertEqual(self.commit("-qm", "Move ergon's files into .ergon/").returncode, 0)

    def test_a_merge_that_cites_a_task_still_lands(self):
        # `ergon accept` lands with `git merge --no-ff`. git updates the checkout before it runs this hook, so the
        # hook can already be the version that refuses the layout. The branch's commits were checked before.
        sh("git", "checkout", "-qb", "task/T-001", cwd=self.root)
        self.commit("-qm", "work", "--no-verify")
        sh("git", "checkout", "-q", "main", cwd=self.root)
        r = sh("git", "merge", "--no-ff", "--no-edit", "-m", "Land it (T-001)", "task/T-001", cwd=self.root,
               env=self.env, check=False)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_a_repo_without_ergon_is_left_alone(self):
        sh("git", "rm", "-q", OLD, cwd=self.root)
        self.assertEqual(self.commit("-qm", "Fix it (T-001)").returncode, 0)
        self.assertIsNone(self.guard("Bash", {"command": "ls"}))
        self.assertEqual(self.ergon("hook", "stop", inp=json.dumps({"cwd": str(self.root)})).stdout, "")


class TestOldWorktree(Project):
    """A worktree on a branch from before the move, in a project that has moved."""

    def test_a_worktree_with_only_the_old_config_uses_the_main_checkouts(self):
        write_config(self.root, "overlap = 3\n")
        sh("git", "commit", "-qam", "new", cwd=self.root)
        sh("git", "checkout", "-qb", "before", cwd=self.root)
        move(self.root, NEW, OLD)
        (self.root / OLD).write_text('overlap = 7\nstate = "tasks"\n')
        sh("git", "commit", "-qam", "as it was", cwd=self.root)
        sh("git", "checkout", "-q", "main", cwd=self.root)
        inside, outside = self.root / ".ergon" / "worktrees" / "E-001", Path(self.tmp.name).resolve() / "out"
        for wt, branch in ((inside, "in"), (outside, "out")):
            with self.subTest(branch=branch):
                sh("git", "worktree", "add", "-q", "-b", branch, str(wt), "before", cwd=self.root)
                self.assertTrue((wt / OLD).exists() and not (wt / NEW).exists())
                code = f"from ergon import config; config.configure({str(wt)!r}); print(config.OVERLAP, config.STATE)"
                r = sh(sys.executable, "-c", code, cwd=wt, env=dict(self.env, PYTHONPATH=str(ERGON.parent)))
                self.assertEqual(r.stdout.strip(), f"3 {self.root / '.ergon' / 'tasks'}")
                self.ergon("new", "task", f"From {branch}", "--tier", "haiku", cwd=wt)
                self.assertFalse((wt / "tasks").exists() or (self.root / "tasks").exists())
                self.assertIsNone(self.guard("Edit", {"file_path": str(wt / "README.md"), "old_string": "a",
                                                      "new_string": "b"}, cwd=wt))
        self.assertEqual(len(list((self.root / ".ergon" / "tasks" / "items").glob("T-*.md"))), 2)


class TestOldTrunk(Project):
    """The move is in the working tree, but the trunk still has only the old config."""
    config = '[signing]\napprovers = ".ergon/approvers"\n'

    def test_local_mode_refuses_until_the_move_is_committed(self):
        self.ergon("new", "task", "Hand stamped", "--tier", "haiku")
        stamp(self.task_file("T-001"))
        move(self.root, NEW, OLD, "back to the old layout")
        text = (self.root / OLD).read_text()
        unsigned = text[:text.index("[signing]")]
        for keep in (True, False):  # with the old file still there, and after a `git mv` that isn't committed
            write_config(self.root, unsigned)
            if not keep:
                sh("git", "rm", "-qf", OLD, cwd=self.root)
            with self.subTest(old_file_kept=keep):
                r = self.ergon("next", check=False)
                self.assertNotEqual(r.returncode, 0)
                self.assertNotIn("T-001", r.stdout)  # the uncommitted config turned no signing off
                self.assertIn("the trunk (main), as committed,", r.stderr)
                self.assertIn("Commit the move to main", r.stderr)
                self.assertIn(SCRIPT, r.stderr)
                self.assertIn("Commit the move to main", self.guard("Bash", {"command": "ls"}) or "")
        write_config(self.root, text)
        sh("git", "add", "-A", cwd=self.root)
        sh("git", "commit", "-qm", "move", cwd=self.root)
        self.assertIn("T-001", self.ergon("check", check=False).stdout)  # signing holds, so the stamp doesn't count
        self.assertNotIn("  T-001  ", self.ergon("next").stdout)


class TestOldFetchedTrunk(Shared):
    def test_shared_mode_refuses_until_the_fetched_trunk_has_the_move(self):
        self.start()
        git = lambda *a: sh("git", *a, cwd=self.a)
        fetch = ("fetch", "-q", str(self.remote), "+refs/heads/main:refs/ergon/trunk")
        move(self.a, NEW, OLD)
        git("commit", "-qm", "the old layout", "--no-verify")
        git("push", "-q", str(self.remote), "main")
        git(*fetch)
        move(self.a, OLD, NEW)  # the move, committed here only: the fetched trunk is what counts
        git("commit", "-qm", "the move", "--no-verify")
        for args in (("next",), ("sync",)):
            r = self.ergon(self.a, *args, check=False)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("main as last fetched from the [shared] remote has", r.stderr)
            self.assertIn("Commit the move, push it to main", r.stderr)
            self.assertIn("`git fetch <remote> +refs/heads/main:refs/ergon/trunk`", r.stderr)
        git("push", "-q", str(self.remote), "main")  # what the refusal says, step by step
        git(*fetch)
        self.ergon(self.a, "next")

    def test_the_approvers_path_of_the_fetched_trunk_is_checked(self):
        self.start()
        cfg = self.a / NEW
        cfg.write_text(cfg.read_text().replace("[shared]\n", '[shared]\napprovers = "keys/approvers"\n'))
        self.ergon(self.a, "next")  # the fetched trunk's table is the one in use, and it is fine
        sh("git", "commit", "-qam", "keys", "--no-verify", cwd=self.a)
        sh("git", "push", "-q", str(self.remote), "main", cwd=self.a)
        sh("git", "fetch", "-q", str(self.remote), "+refs/heads/main:refs/ergon/trunk", cwd=self.a)
        r = self.ergon(self.a, "next", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("[shared] approvers must be a path inside .ergon/, like .ergon/approvers", r.stderr)
        self.assertIn("refs/ergon/trunk`", r.stderr)


class TestPathSettings(Project):
    # setting -> (the config with %s for the value, the old default or a usual old value)
    SETTINGS = {"state": ("state = %s\n", "tasks"),
                "worktrees": ("worktrees = %s\n", ".claude/worktrees"),
                "concepts": ("concepts = %s\n", "concepts.toml"),
                "worker_rules": ("worker_rules = %s\n", "docs/WORKER.md"),
                "policies": ("policies = %s\n", "policies.md"),
                "retired": ("retired = %s\n", "retired.txt"),
                "[gates] repros": ("[gates]\nrepros = %s\n", "tests/harden"),
                "[signing] approvers": ("[signing]\napprovers = %s\n", "keys/approvers"),
                "[shared] approvers": ("[shared]\nremote = \"origin\"\napprovers = %s\n", "keys/approvers")}

    def test_the_table_names_every_checked_setting(self):
        self.assertEqual(set(self.SETTINGS), set(config.ERGON_PATHS))

    def test_a_path_outside_dot_ergon_is_refused_with_its_name_and_the_new_path(self):
        for name, (text, old) in self.SETTINGS.items():
            for value in (old, "../x", "/tmp/x", ".ergon/../x", ".ergon", ".ergonx/y"):
                with self.subTest(name=name, value=value):
                    write_config(self.root, text % json.dumps(value))
                    r = self.ergon("next", check=False)
                    self.assertNotEqual(r.returncode, 0)
                    self.assertIn(f"{name} must be a path inside .ergon/, like {config.ERGON_PATHS[name]}, "
                                  f"got {value!r}", r.stderr)
                    self.assertNotIn("Traceback", r.stderr)
            # the guard doesn't take the project for one without ergon
            self.assertIn(name, self.guard("Bash", {"command": "ls"}) or "")

    def test_the_new_paths_and_the_projects_own_documents_are_accepted(self):
        for name, (text, _) in self.SETTINGS.items():
            with self.subTest(name=name):
                write_config(self.root, text % json.dumps(config.ERGON_PATHS[name]))
                self.ergon("next")
        write_config(self.root, 'map = "docs/map"\nlog = "../TODO.md"\n')
        self.ergon("next")

    def test_a_symlink_out_of_dot_ergon_is_refused(self):
        (self.root / "out").mkdir()
        (self.root / ".ergon" / "trees").symlink_to(self.root / "out")
        write_config(self.root, 'worktrees = ".ergon/trees"\n')
        r = self.ergon("next", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("worktrees must be a path inside .ergon/", r.stderr)


class TestGuardedState(Project):
    def test_shell_writes_to_task_files_run_logs_and_approvals_are_refused(self):
        self.ergon("new", "task", "Fix it", "--tier", "haiku")
        rel = self.task_file("T-001").relative_to(self.root)
        for path, why in ((rel, "task files"), (".ergon/tasks/epics/E-001-x/EPIC.md", "task files"),
                          (".ergon/tasks/runs/T-001-x.json", "runs/"), (".ergon/tasks/runs/history.jsonl", "runs/"),
                          (".ergon/tasks/approvals/20261224-a", "approvals/")):
            name = Path(path).relative_to(".ergon")
            for cmd in (f"echo x > {path}", f"rm {path}", f"sed -i '' s/a/b/ {self.root / path}",
                        f"cd .ergon && cp /tmp/x {name}", f"cd .ergon/tasks && rm {Path(*name.parts[1:])}"):
                for extra in ((), ("--worker",)):
                    with self.subTest(cmd=cmd, extra=extra):
                        self.assertIn(why, self.guard("Bash", {"command": cmd}, *extra) or "")
            self.assertIsNone(self.guard("Bash", {"command": f"cat {path}"}))

    def test_the_whole_folder_and_the_config_are_refused_too(self):
        for cmd in ("rm -rf .ergon", "mv .ergon /tmp/x", "rm -rf .ergon/tasks", f"echo 'state = 1' > {NEW}"):
            with self.subTest(cmd=cmd):
                self.assertIsNotNone(self.guard("Bash", {"command": cmd}))


class TestRecord(Project):
    """What was recorded before the move still reads the same after it."""

    def test_signing_since_is_the_same_day_before_and_after_the_move(self):
        root = Path(self.tmp.name).resolve() / "dated"
        git_init(root)

        def commit(day, text, path):
            write_config(root, "") if path == NEW else None
            (root / path).write_text(text)
            sh("git", "add", "-A", cwd=root)
            when = f"{day}T12:00:00+00:00"
            sh("git", "commit", "-qm", "config", cwd=root, env=clean_env(GIT_AUTHOR_DATE=when, GIT_COMMITTER_DATE=when))
        since = lambda: gitops.signing_since()
        with mock.patch.object(config, "HOME", root, create=True), mock.patch.object(config, "MAIN", "main", create=True):
            commit("2026-01-02", 'state = "tasks"\n', OLD)
            commit("2026-03-04", 'state = "tasks"\n\n[signing]\napprovers = "keys"\n', OLD)
            self.assertEqual(since(), "2026-03-04")
            sh("git", "rm", "-q", "--cached", OLD, cwd=root)
            (root / OLD).unlink()
            # a short config whose lines all change: git doesn't see a rename in this commit
            commit("2026-12-24", '# moved\nstate = ".ergon/tasks"\nworktrees = ".ergon/worktrees"\n\n'
                                 '[signing]\napprovers = ".ergon/approvers"\n', NEW)
            self.assertNotIn("R", sh("git", "log", "-1", "--format=", "--name-status", "-M", cwd=root).stdout.split("\t")[0])
            self.assertEqual(since(), "2026-03-04")

    def test_a_log_that_an_old_row_names_opens_from_the_current_runs_folder(self):
        configure(self)
        config.RUNS.mkdir(parents=True, exist_ok=True)
        (config.RUNS / "T-001-1.json").write_text(json.dumps({"result": "the worker's last words"}))
        (config.RUNS / "T-001-1-verify.log").write_text("3 failed\n")
        (config.ITEMS / "secret.json").write_text(json.dumps({"result": "secret"}))
        for runs in ("tasks/runs", ".ergon/tasks/runs"):  # a row from before the move, and one from after it
            with self.subTest(runs=runs):
                self.assertEqual(history.log_path(f"{runs}/T-001-1.json"), config.RUNS / "T-001-1.json")
                self.assertIn("the worker's last words", diagnose.run_log({"log": f"{runs}/T-001-1.json"})[1])
                self.assertEqual(serve.log_href(f"{runs}/T-001-1.json"), "/runs/T-001-1.json")
                tail, log = fix_rounds.verify_detail(f"red (full output {runs}/T-001-1-verify.log)")
                self.assertEqual((tail, log), ("3 failed", config.RUNS / "T-001-1-verify.log"))
                self.assertIn(str(config.RUNS / "T-001-1-review.json"),
                              repro.veto_lines(f"no (review log {runs}/T-001-1-review.json)"))
                for out in ("../items/secret.json", "../../../README.md", "x/../../items/secret.json"):
                    self.assertIn("isn't under the runs folder", diagnose.run_log({"log": f"{runs}/{out}"})[1], out)
                    self.assertIsNone(serve.log_href(f"{runs}/{out}"), out)
        for out in (".ergon/tasks/items/secret.json", "../x.json", "/etc/hosts"):  # no runs folder in the name
            self.assertIn("isn't under the runs folder", diagnose.run_log({"log": out})[1], out)
            self.assertIsNone(serve.log_href(out), out)


if __name__ == "__main__":
    unittest.main()
