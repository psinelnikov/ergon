"""Tests for `ergon epic` (split from test_ergon.py, T-436); shared fixtures live in test_ergon.py.

Run: python3 tests/run_parallel.py (in parallel), or python3 -m unittest discover -s tests
"""
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import textwrap
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import ergon  # noqa: E402
from test_ergon import fake_claude, BREAKDOWN_REPLY, DispatchProject, ERGON, FAKE_EPIC_CLAUDE, FAKE_SHEBANG, LENS_OPTIONS, Project, SKILL_DIR, approve_epic, clean_env, has_pty, history, sh, skill_docs, stamp  # noqa: E402


class TestEpicBranch(Project):
    def test_dry_run_estimate_counts_the_epic_resolver(self):
        self.ergon("new", "epic", "Big thing")
        approve_epic(self)
        self.ergon("new", "task", "Part one", "--tier", "haiku", "--epic", "E-001")
        stamp(self.task_file("T-001"))
        args = ("dispatch", "--dry-run", "--budget-total", "100%", "--budget", "1%")
        with_resolver = self.ergon(*args).stdout
        m = re.search(r"estimated at most (\d+) calls for 1 task", with_resolver)
        self.assertIn("1 epic resolver call", with_resolver)
        (self.root / ".ergon/config.toml").write_text("conflict_rounds = 0\n" + (self.root / ".ergon/config.toml").read_text())
        without = self.ergon(*args).stdout
        m0 = re.search(r"estimated at most (\d+) calls for 1 task", without)
        self.assertNotIn("resolver", without)
        # conflict_rounds = 1 adds its worker round and the 2 verify fix rounds that rerun on the
        # merge after it (T-111), and the resolver one more call
        self.assertEqual(float(m.group(1)) - float(m0.group(1)), 4.0)

    def test_epic_lifecycle(self):
        self.ergon("new", "epic", "Big thing")
        approve_epic(self)  # a human approves the brief, which opens it (T-098)
        self.ergon("new", "task", "Part one", "--tier", "sonnet", "--epic", "E-001")
        stamp(self.task_file("T-001"))
        r = self.ergon("set", "T-001", "status=doing", check=False)
        self.assertNotEqual(r.returncode, 0)
        wt = self.root / ".ergon" / "worktrees" / "E-001"
        self.assertTrue(wt.is_dir())
        self.ergon("set", "T-001", "status=doing", cwd=wt)
        (wt / "part1.txt").write_text("x\n")
        sh("git", "add", "-A", cwd=wt)
        sh("git", "commit", "-qm", "Add part one (T-001)", cwd=wt)
        self.ergon("set", "T-001", "status=done", cwd=wt)
        log = sh("git", "log", "-1", "--format=%B", "main", cwd=self.root).stdout
        self.assertIn("Merge E-001: Big thing", log)
        self.assertIn("Add part one (T-001)", log)
        self.assertIn("status: done", (self.root / ".ergon/tasks/epics").glob("E-001-*/EPIC.md").__next__().read_text())
        branches = sh("git", "branch", "--list", "epic/*", cwd=self.root).stdout
        self.assertEqual(branches.strip(), "")


    def test_bookkeeping_moves_work_from_the_main_checkout(self):
        """T-451: only status=doing is tied to the epic's checkout; ready/blocked/done/dropped are
        queue bookkeeping on shared task files and work from anywhere."""
        self.ergon("new", "epic", "Big thing")
        approve_epic(self)
        for n in ("One", "Two"):
            self.ergon("new", "task", n, "--tier", "sonnet", "--epic", "E-001")
        for t in ("T-001", "T-002"):
            stamp(self.task_file(t))
        self.ergon("set", "T-001", "status=doing", check=False)  # opens the worktree, refuses
        self.assertTrue((self.root / ".ergon" / "worktrees" / "E-001").is_dir())
        r = self.ergon("set", "T-001", "status=doing", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("cd there", r.stdout + r.stderr)
        for st in ("blocked", "ready"):
            self.ergon("set", "T-001", f"status={st}")
            self.assertIn(f"status: {st}", self.task_file("T-001").read_text())
        # done with no citing commit warns, from main; finishing the last open task closes the epic
        wt = self.root / ".ergon" / "worktrees" / "E-001"
        self.ergon("set", "T-001", "status=doing", cwd=wt)
        r = self.ergon("set", "T-001", "status=done")
        self.assertIn("cites T-001", r.stdout + r.stderr)
        self.ergon("set", "T-002", "status=doing", cwd=wt)
        self.ergon("set", "T-002", "status=done")  # set has no dropped move (AGENT_MOVES); close does that
        self.assertIn("status: done", self.task_file("T-002").read_text())
        self.assertIn("status: done", next((self.root / ".ergon/tasks/epics").glob("E-001-*/EPIC.md")).read_text())


class TestWorktreeAddRetried(Project):
    """T-643: a parallel `git worktree prune` can fail any `git worktree add` once."""

    def failing_first_add(self):
        """Put a git on PATH whose first `worktree add` dies. Returns its count of tries."""
        bin_dir = Path(self.tmp.name) / "shim"
        bin_dir.mkdir()
        count = bin_dir / "adds"
        shim = bin_dir / "git"
        shim.write_text(f"""#!/bin/sh
case " $* " in *" worktree add "*)
    echo x >> "{count}"
    if [ "$(wc -l < "{count}")" -le 1 ]; then
        echo "fatal: could not open '.git/worktrees/x/locked' for writing" >&2
        exit 128
    fi ;;
esac
exec "{shutil.which("git")}" "$@"
""")
        shim.chmod(0o755)
        self.env = dict(self.env, PATH=f"{bin_dir}{os.pathsep}{self.env['PATH']}")
        return lambda: len(count.read_text().splitlines())

    def python(self, code):
        env = dict(self.env, PYTHONPATH=str(Path(ergon.__file__).resolve().parent.parent))
        code = "from ergon import config, fill, shared\nconfig.configure()\n" + textwrap.dedent(code)
        return subprocess.run([sys.executable, "-c", code], cwd=self.root, env=env, capture_output=True, text=True)

    def test_opening_an_epic(self):
        self.ergon("new", "epic", "Big thing")
        approve_epic(self)
        tries = self.failing_first_add()
        self.ergon("start", "E-001")
        self.assertEqual(tries(), 2)
        self.assertTrue((self.root / ".ergon" / "worktrees" / "E-001" / ".git").is_file())

    def test_fill_checking_out_an_epic_branch(self):
        sh("git", "branch", "epic/x", cwd=self.root)
        tries = self.failing_first_add()
        r = self.python("""
            with fill.checkout_of("epic/x") as folder:
                assert (folder / ".git").is_file()
        """)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(tries(), 2)

    def test_attaching_the_shared_state_worktree(self):
        sh("git", "branch", "state-x", cwd=self.root)
        tries = self.failing_first_add()
        r = self.python("""
            shared.branch = lambda: "state-x"
            shared.attach(checkout=False)
        """)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(tries(), 2)
        self.assertEqual(sh("git", "branch", "--show-current", cwd=self.root / ".ergon/tasks").stdout.strip(), "state-x")

    def test_a_prune_between_the_move_and_the_repair(self):
        """T-645: until the repair, the state worktree's entry points at a path that is gone."""
        sh("git", "branch", "state-x", cwd=self.root)
        r = self.python("""
            shared.branch = lambda: "state-x"
            real = shared.git
            def git(*args, **kw):
                if args[:2] == ("worktree", "repair"):
                    real("worktree", "prune", cwd=config.HOME)
                return real(*args, **kw)
            shared.git = git
            shared.attach(checkout=False)
        """)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sh("git", "branch", "--show-current", cwd=self.root / ".ergon/tasks").stdout.strip(), "state-x")
        self.assertNotIn("locked", sh("git", "worktree", "list", "--porcelain", cwd=self.root).stdout)

    def test_a_failed_move_leaves_an_entry_a_prune_clears(self):
        sh("git", "branch", "state-x", cwd=self.root)
        r = self.python("""
            shared.branch = lambda: "state-x"
            def fail(*args):
                raise OSError("no move")
            shared.os.replace = fail
            shared.attach(checkout=False)
        """)
        self.assertIn("no move", r.stderr)
        sh("git", "worktree", "prune", cwd=self.root)
        self.assertNotIn("state-x", sh("git", "worktree", "list", "--porcelain", cwd=self.root).stdout)


class TestEpicQuestions(Project):
    """`ergon new epic` in a person's terminal asks why and when it's done (T-286)."""

    def setUp(self):
        super().setUp()
        self.bin = Path(self.tmp.name) / "bin"
        self.bin.mkdir()
        (self.bin / "claude").write_text(fake_claude(FAKE_EPIC_CLAUDE.replace("#!PYTHON", f"#!{sys.executable}")))
        (self.bin / "claude").chmod(0o755)
        self.base = clean_env(PATH=f"{self.bin}:{os.environ['PATH']}", EPIC_TMP=self.tmp.name)
        self.base.pop("ERGON_ASK_STDIN", None)

    def ask(self, *flags, answers=(), **env):
        r = self.ergon("new", "epic", "Shorter reviews", *flags, inp="".join(a + "\n" for a in answers),
                       env=dict(self.base, ERGON_ASK_STDIN="1", **env))
        for prompt in self.prompts(r):
            self.assertLessEqual(len(self.listed(prompt)), 4, prompt)
            self.assertIn("or your own words", prompt)
            self.assertIn("several combine", prompt)
            self.assertNotIn("recommend", prompt.lower())
            self.assertNotIn("\x1b", prompt)
        return r

    def prompts(self, r):
        return re.findall(r"(?s)\n(.*?leave it empty\])", r.stdout)

    def listed(self, prompt):
        return re.findall(r"^  \d\. (.*)$", prompt, re.M)

    def calls(self):
        f = Path(self.tmp.name) / "calls"
        return [json.loads(l) for l in f.read_text().splitlines()] if f.exists() else []

    def brief(self):
        text = next((self.root / ".ergon/tasks" / "epics").glob("E-*/EPIC.md")).read_text()
        self.ergon("check")
        return [x.strip() for x in re.search(r"(?s)## Why\n(.*?)## When it's done\n(.*?)## Goal\n", text).groups()]

    def test_a_vague_why_is_followed_up_and_a_concrete_answer_is_written_word_for_word(self):
        why, done = "My  reviewers wait *two* days — and OKAY nobody knows why", "`ergon stats` prints OKAY hours per review"
        r = self.ask(answers=["faster reviewing", "quick", why, done], EPIC_OK="OKAY")
        self.assertEqual(self.brief(), [why, done])
        ps = self.prompts(r)
        self.assertEqual(len(ps), 4, r.stdout)
        self.assertIn("What problem does someone have today?", ps[0])
        self.assertIn("Who needs faster reviewing?", ps[1])
        self.assertEqual(self.listed(ps[1]), sorted(self.listed(ps[1])))  # the order says nothing
        self.assertEqual(len(self.listed(ps[1])), 4)
        for x in self.listed(ps[1]):  # the one that has nothing to do with the answer isn't shown
            self.assertIn("faster reviewing", x)
        for x in self.listed(ps[2]):
            self.assertIn("quick", x)
        self.assertIn("How could someone check?", ps[3])
        known = [c["known"] for c in self.calls()]
        self.assertEqual(known, [
            {"epic": "Shorter reviews"},
            {"epic": "Shorter reviews", "earlier_vague_answers": [], "answer": "faster reviewing"},
            {"epic": "Shorter reviews", "earlier_vague_answers": ["faster reviewing"], "answer": "quick"},
            {"epic": "Shorter reviews", "earlier_vague_answers": ["faster reviewing", "quick"], "answer": why},
            {"epic": "Shorter reviews", "why": why},
            {"epic": "Shorter reviews", "why": why, "earlier_vague_answers": [], "answer": done}])
        for c in self.calls():  # a cheap call with no tools, in an empty folder
            self.assertEqual(c["argv"], ["-p", "--model", "claude-haiku-5-5", "--tools", "", "--strict-mcp-config",
                                         "--output-format", "json"])
            self.assertEqual(c["cwd"], [])

    def test_a_picked_suggestion_is_written_as_shown_and_not_judged(self):
        r = self.ask(answers=["9", "2", "vague", "1."])
        ps = self.prompts(r)
        self.assertIn("There is no 9 in the list", ps[1])
        self.assertEqual(self.listed(ps[0]), self.listed(ps[1]))
        self.assertEqual(self.brief(), [self.listed(ps[1])[1], self.listed(ps[3])[0]])
        self.assertIn("vague", self.brief()[1])
        self.assertEqual([c["known"].get("answer") for c in self.calls()], [None, None, "vague"])

    def test_several_picked_numbers_combine_their_texts_with_no_clarifying_round(self):  # T-303
        r = self.ask(answers=["1 4", "2 and 3 - if no UI work, show diagrams"])
        ps = self.prompts(r)
        self.assertEqual(len(ps), 2, r.stdout)
        why, done = self.listed(ps[0]), self.listed(ps[1])
        dot = lambda t: t if t.endswith((".", "!", "?", "…")) else t + "."
        self.assertEqual(self.brief(), [f"{dot(why[0])} {dot(why[3])}",
                                        f"{dot(done[1])} {dot(done[2])} if no UI work, show diagrams"])
        self.assertEqual([c["known"].get("answer") for c in self.calls()], [None, None])  # nothing judged

    def test_a_number_off_the_list_inside_a_longer_answer_is_judged_with_the_options_shown(self):  # T-303
        r = self.ask(answers=["1 and 9 more", "", ""])
        ps = self.prompts(r)
        self.assertEqual(len(ps), 3, r.stdout)
        judged = self.calls()[1]["known"]
        self.assertEqual(judged["answer"], "1 and 9 more")
        self.assertEqual(judged["options_shown"], self.listed(ps[0]))
        self.assertEqual(self.brief(), ["", ""])

    def test_resolving_picks(self):  # T-303
        from ergon import tasks
        shown = ["Alpha", "Bravo.", "Charlie", "Delta"]
        for got, want in (("1 and 4", "Alpha. Delta."), ("2, 3", "Bravo. Charlie."), ("4+1", "Delta. Alpha."),
                          ("1 4", "Alpha. Delta."), ("3  1 2", "Charlie. Alpha. Bravo."), ("1 3 - also X", "Alpha. Charlie. also X"),
                          ("1 2 people wait", None), ("1 9", None),
                          ("2 & 2", "Bravo."), ("2 and 3 — also X, Y", "Bravo. Charlie. also X, Y"),
                          ("3: only for admins", "Charlie. only for admins"),
                          ("1 and 9 more", None), ("9 and 1 - also X", None), ("1, 2 people wait", None),
                          ("2 days of waiting", None), ("people wait", None)):
            self.assertEqual(tasks.resolve_picks(got, shown), want, got)
        for answer, want in (("1 and 9 more", True), ("reviewers wait 2 days", True), ("wait 12 days", False),
                             ("v1.2 is slow", False), ("nothing numbered", False)):
            self.assertEqual(tasks._names_a_pick(answer, shown), want, answer)

    def test_an_empty_answer_leaves_the_section_empty_and_says_breakdown_will_ask(self):
        r = self.ask(answers=["vague", "", "", "unread"])
        self.assertEqual(self.brief(), ["", ""])
        self.assertIn("Why is left empty: breakdown will ask for it later", r.stderr)
        self.assertIn("When it's done is left empty: breakdown will ask for it later", r.stderr)

    def test_the_answers_run_out(self):  # end of input is an empty answer, and no model call is spent on it
        r = self.ask()
        self.assertEqual((self.brief(), self.prompts(r), self.calls()), (["", ""], [], []))

    def test_a_flag_skips_its_question_and_both_skip_all(self):
        r = self.ask("--why", "Reviews stall", answers=["1"])
        self.assertEqual(len(self.prompts(r)), 1)
        self.assertNotIn("Why do you want", r.stdout)
        self.assertEqual(self.brief(), ["Reviews stall", self.listed(self.prompts(r)[0])[0]])
        self.assertEqual([c["known"] for c in self.calls()], [{"epic": "Shorter reviews", "why": "Reviews stall"}])

    def test_the_other_flag_skips_its_question(self):
        r = self.ask("--when-done", "It prints 1", answers=["1"])
        self.assertEqual(len(self.prompts(r)), 1)
        self.assertNotIn("How could someone check", r.stdout)
        self.assertEqual(self.brief()[1], "It prints 1")

    def test_both_flags_skip_all_prompting(self):
        r = self.ask("--why", "Reviews stall", "--when-done", "", answers=["1", "1"])
        self.assertEqual(self.brief(), ["Reviews stall", ""])
        self.assertEqual((self.prompts(r), self.calls(), r.stderr), ([], [], ""))

    def test_nothing_is_read_in_an_agent_shell_or_without_a_terminal(self):
        # stdin is a pipe nobody writes to or closes: reading it would hang
        for env in ({"CLAUDECODE": "1"}, {"AI_AGENT": "1"}, {"CLAUDECODE": "1", "ERGON_ASK_STDIN": "1"}, {}):
            p = subprocess.Popen([sys.executable, str(ERGON), "new", "epic", "Big thing"], cwd=self.root,
                                 env=dict(self.base, **env), stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                self.assertEqual(p.wait(timeout=30), 0, env)
                self.assertRegex(p.stdout.read(), r"\A\S+/EPIC\.md\n\Z")
            finally:
                p.kill()
                for f in (p.stdin, p.stdout, p.stderr):
                    f.close()
        self.assertEqual(self.brief(), ["", ""])
        self.assertEqual(self.calls(), [])

    def test_without_claude_the_fixed_suggestions_and_checks_do_it(self):
        why, done = "Our reviewers wait two days for a build", "The board page shows how long each one waited"
        for n, env in enumerate(({"EPIC_EXIT": "1"}, {"EPIC_RAW": "sure, happy to help"}, {"EPIC_RAW": "{nope}"}), 1):
            r = self.ask(answers=["faster deploys.", why, "deploys are nicer", done], **env)
            ps = self.prompts(r)
            self.assertEqual(len(ps), 4, r.stdout)
            self.assertIn("“faster deploys”", ps[1])
            for p, said in ((ps[1], "faster deploys"), (ps[3], "deploys are nicer")):
                self.assertEqual(len(self.listed(p)), 4)
                for x in self.listed(p):
                    self.assertIn(said, x)
            self.assertEqual(self.brief(), [why, done])
            self.assertEqual(len(self.calls()), n)  # one failure, and it isn't called again
            self.assertEqual(r.stderr.count("no answer from claude"), 1)
            sh("rm", "-r", str(next((self.root / ".ergon/tasks" / "epics").glob("E-*"))), cwd=self.root)

    def test_a_suggestion_unlike_the_answer_gives_way_to_ones_built_from_it(self):
        raw = json.dumps({"concrete": False, "question": "We recommend what?", "suggestions": ["One thing", "Two things"]})
        r = self.ask(answers=["faster deploys", "1"], EPIC_RAW=raw)
        p = self.prompts(r)[1]
        self.assertTrue(all("faster deploys" in x for x in self.listed(p)), p)
        self.assertIn("Who runs into “faster deploys”", p)

    def test_the_fixed_check(self):
        from ergon import tasks
        for key, q in tasks.EPIC_QUESTIONS.items():  # what it offers passes it, and stays within the limit
            self.assertEqual(len(q["fixed"]), 4)
            self.assertEqual(len(q["built"]), 4)
            for x in q["fixed"] + [b.format(said="deploys") for b in q["built"]]:
                self.assertTrue(tasks.concrete(key, x), x)
        for key, text, want in (
                ("why", "make it better", False), ("why", "I want the app to be nicer", False),
                ("why", "Users are great and happy", False), ("why", "it's too slow", False),
                ("why", "New users can't find the export button", True),
                ("why", "I re-type every invoice by hand on Fridays", True),
                ("when_done", "it works well for everyone", False), ("when_done", "users are happy", False),
                ("when_done", "the whole product feels modern", False),
                ("when_done", "`ergon board` prints the wait next to each task", True),
                ("when_done", "A user can download their invoices as CSV", True)):
            self.assertEqual(tasks.concrete(key, text), want, text)

    def test_a_slow_or_missing_claude_is_given_up_on(self):
        from unittest import mock
        from ergon import config, tasks
        config.configure(self.root)
        (self.bin / "claude").write_text(fake_claude(f"#!{sys.executable}\nimport subprocess, time\n"
                                                     'subprocess.Popen(["sleep", "60"])\ntime.sleep(60)\n'))
        with mock.patch.dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}"), \
                mock.patch.object(tasks, "EPIC_ASK_TIMEOUT", 1):
            start = time.monotonic()
            self.assertIsNone(tasks._claude_json("hi"))
            self.assertLess(time.monotonic() - start, 20)
        with mock.patch.object(tasks.shutil, "which", return_value=None), \
                mock.patch.object(tasks.subprocess, "Popen", side_effect=AssertionError("ran")):
            self.assertIsNone(tasks._claude_json("hi"))

    def pty_until(self, fd, limit=30):
        """A reader of the pty master `fd`: until(text) waits for `text`, dropping what it read up to it.
        Invariants: every pass checks the deadline; an empty read or OSError is the child closing the
        pty (macOS reports it readable with b"", not an error), so it fails with what was seen."""
        import select
        seen = ""

        def until(text):
            nonlocal seen
            end = time.monotonic() + limit
            while text not in seen:
                left = end - time.monotonic()
                if left <= 0 or not select.select([fd], [], [], left)[0]:
                    self.fail(f"timed out waiting for {text!r}; seen: {seen!r}")
                try:
                    data = os.read(fd, 4096)
                except OSError:
                    data = b""
                if not data:
                    self.fail(f"child closed the terminal before {text!r}; seen: {seen!r}")
                seen += data.decode(errors="replace")
            seen = seen.split(text, 1)[1]
        return until

    def pty_reap(self, pid, fd, limit=10):
        """Kill the child and reap it, polling up to `limit` s (never blocks forever, T-610).
        Closing the master first matters: a child stuck in exit() flushing to the pty (tcdrain) ignores
        SIGKILL until the terminal is closed, and a bare waitpid(pid, 0) then hung for 300 s under load.
        It also closes `fd`."""
        try:
            os.kill(pid, 9)
        except ProcessLookupError:
            pass
        os.close(fd)
        end = time.monotonic() + limit
        while time.monotonic() < end:
            try:
                if os.waitpid(pid, os.WNOHANG)[0]:
                    return
            except ChildProcessError:
                return
            time.sleep(0.05)

    def pty_wait(self, pid, fd, limit=30):
        """The child's exit code, polling waitpid up to `limit` s; then kill it and fail (never blocks forever).
        The caller's finally reaps the killed child."""
        import select
        end = time.monotonic() + limit
        while time.monotonic() < end:
            done, status = os.waitpid(pid, os.WNOHANG)
            if done:
                return os.waitstatus_to_exitcode(status)
            # Keep draining the master: a child exiting with unread output on its pty can sit in close()
            # (tcdrain) until someone reads, which looked like a hang under load (T-610).
            if select.select([fd], [], [], 0.05)[0]:
                try:
                    if not os.read(fd, 4096):
                        time.sleep(0.05)
                except OSError:
                    time.sleep(0.05)
        os.kill(pid, 9)
        self.fail(f"child {pid} still running after {limit} s")

    @unittest.skipUnless(has_pty(), "no pseudo-terminal here (a dispatched worker's sandboxed Bash, T-464)")
    def test_in_a_real_terminal_it_asks_and_holds_no_lock_meanwhile(self):
        import pty
        pid, fd = pty.fork()
        if pid == 0:
            os.chdir(self.root)
            os.execve(sys.executable, [sys.executable, str(ERGON), "new", "epic", "Shorter reviews"], self.base)
        until = self.pty_until(fd)
        try:
            until("leave it empty]")
            self.ergon("new", "task", "Meanwhile", "--tier", "haiku")  # would wait for a held lock
            os.write(fd, b"1\n")
            until("leave it empty]")
            os.write(fd, b"\n")
            until("breakdown will ask for it later")
            until("EPIC.md")
            self.assertEqual(self.pty_wait(pid, fd), 0)
            pid = None
        finally:
            if pid:
                self.pty_reap(pid, fd)
            else:
                os.close(fd)
        self.assertEqual(self.brief(), ["Mike Shorter reviews for people who wait", ""])

    @unittest.skipUnless(has_pty(), "no pseudo-terminal here (a dispatched worker's sandboxed Bash, T-464)")
    def test_arrow_keys_edit_the_answer_and_never_reach_it(self):  # T-302
        import pty
        try:
            import readline  # noqa: F401
        except ImportError:
            self.skipTest("no readline here: the /dev/tty fallback strips escapes (unit test below)")
        pid, fd = pty.fork()
        if pid == 0:
            os.chdir(self.root)
            os.execve(sys.executable, [sys.executable, str(ERGON), "new", "epic", "Shorter reviews"],
                      dict(self.base, EPIC_OK="OKAY"))
        until = self.pty_until(fd)
        try:
            until("leave it empty]")
            # Left, Left, Right, then the missing "to"; Home, then "OKAY"; End, then Left and Right back
            os.write(fd, b"users can't find the export butn\x1b[D\x1b[D\x1b[Cto"
                         b"\x1b[HOKAY \x1b[F\x1b[D\x1b[C\n")
            until("leave it empty]")
            os.write(fd, b"\n")
            until("EPIC.md")
            self.assertEqual(self.pty_wait(pid, fd), 0)
            pid = None
        finally:
            if pid:
                self.pty_reap(pid, fd)
            else:
                os.close(fd)
        self.assertEqual(self.brief(), ["OKAY users can't find the export button", ""])

    def test_escape_sequences_read_without_line_editing_are_dropped(self):  # T-302
        from ergon import gates
        for raw, want in (("1 and 4 - diagrams with new additions\x1b[D\x1b[", "1 and 4 - diagrams with new additions"),
                          ("ab\x1b[Dc\x1b[1;5C\x1bOH\x1b[3~d\x1b", "abcd"), ("plain words", "plain words")):
            self.assertEqual(gates._no_escapes(raw), want)
        # stdin redirected: the answer is read from /dev/tty without editing, and arrow keys are stripped
        from unittest import mock
        import io
        tty = io.StringIO("New users\x1b[D\x1b[C can't find it\n")
        env = {k: v for k, v in os.environ.items() if k not in ("CLAUDECODE", "AI_AGENT", "ERGON_ASK_STDIN")}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(gates, "_edits_lines", return_value=False), \
                mock.patch("builtins.open", side_effect=lambda f, m="r", *a, **k: tty if "r" in m else io.StringIO()):
            self.assertEqual(gates.ask("why? "), "New users can't find it")


class TestEpicApproval(Project):
    """Epics start proposed; a human's `approve E-NNN` approves the brief and opens them (T-098)."""

    def epic_file(self, eid="E-001"):
        return next((self.root / ".ergon/tasks" / "epics").glob(f"{eid}-*/EPIC.md"))

    def test_new_epic_writes_why_and_when_done_word_for_word(self):
        why = "Reviewers  keep asking: *why* this?  — twice"
        done = "Every brief says why; and `check` is green."
        self.ergon("new", "epic", "Big thing", "--why", why, "--when-done", done)
        text = self.epic_file().read_text()
        self.assertIn(f"## Why\n\n{why}\n\n## When it's done\n\n{done}\n\n## Goal\n", text)
        self.ergon("check")

    def test_new_epic_without_flags_leaves_both_empty_and_never_reads_stdin(self):
        # an agent shell with stdin a pipe nobody writes to or closes: reading it would hang
        p = subprocess.Popen([sys.executable, str(ERGON), "new", "epic", "Big thing"], cwd=self.root,
                             env=clean_env(CLAUDECODE="1"), stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.assertEqual(p.wait(timeout=30), 0, p.stderr.read())
        finally:
            if p.poll() is None:
                p.kill()
            p.stdin.close()
            p.stdout.close()
            p.stderr.close()
        text = self.epic_file().read_text()
        self.assertIn("## Why\n\n## When it's done\n\n## Goal\n", text)

    def test_new_task_refuses_why_and_when_done(self):
        for flag in ("--why", "--when-done"):
            r = self.ergon("new", "task", "Part", "--tier", "haiku", flag, "x", check=False)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("for `ergon new epic` only", r.stderr)
        self.assertEqual(list((self.root / ".ergon/tasks" / "items").glob("T-*.md")), [])

    def test_new_human_task_has_commands_heading(self):
        for tier in ("human", "easy"):
            self.ergon("new", "task", f"Task {tier}", "--tier", tier)
        files = list((self.root / ".ergon/tasks" / "items").glob("T-*.md"))
        for path in files:
            text = path.read_text()
            if "tier: human" in text:
                self.assertIn("## Done when\n\n## Commands\n\n## Notes", text)
            else:
                self.assertNotIn("## Commands", text)
        self.assertEqual(len(files), 2)

    def test_skill_core_is_short_and_names_each_reference_file(self):  # T-405
        """Every session loads SKILL.md, so it stays under 40,000 bytes; the rest lives in
        reference files it names, and short lines keep one grep hit from dumping a paragraph."""
        core = (SKILL_DIR / "SKILL.md").read_text()
        self.assertLess(len(core.encode()), 40000)
        refs = sorted(f.name for f in SKILL_DIR.glob("*.md") if f.name != "SKILL.md")
        self.assertTrue(refs)
        for name in refs:
            # each named on its own bullet with when to read it (lines are wrapped, so flatten)
            self.assertRegex(" ".join(core.split()), r"- `%s`: [^`]*(?:`[^`]*`[^`]*)*?Read it (?:when|before)" % re.escape(name), name)
        for f in SKILL_DIR.glob("*.md"):
            for n, line in enumerate(f.read_text().splitlines(), 1):
                self.assertLessEqual(len(line), 400, f"{f.name}:{n}")

    def test_skill_tells_agents_to_ask_why_and_when_done_before_new_epic(self):  # T-287
        skill = (SKILL_DIR / "SKILL.md").read_text()  # the core: every session needs this one
        start = skill.index("### Before `ergon new epic`: ask why, and what done looks like")
        section = skill[start:skill.index("\n## Epics → tasks", start)]
        for want in ("--why", "--when-done", "at most 4 suggestions", "own words", "ask again",
                     "in the person's words", "goes in Goal", "A dispatched agent",
                     "with both sections empty", "says so in its final report"):
            self.assertIn(want, " ".join(section.split()))  # lines are wrapped
        self.assertIsNone(re.search(r"(?i)recommend", section))
        # the worked exchange ends in a real `new epic` command with both flags
        self.assertRegex(section, r'ergon new epic "[^"]+" \\\n  --why "[^"]+" \\\n  --when-done "')

    def test_an_agents_epic_is_proposed_and_its_tasks_wait_until_a_human_approves_it(self):
        agent = clean_env(CLAUDECODE="1")
        self.ergon("new", "epic", "Big thing", env=agent)
        text = self.epic_file().read_text()
        self.assertIn("\nstatus: proposed\n", text)
        self.assertIn("\napproved:\n", text)
        self.ergon("new", "task", "Part one", "--tier", "haiku", "--category", "chore", "--epic", "E-001", env=agent)
        self.ergon("new", "task", "Part two", "--tier", "haiku", "--category", "chore", "--epic", "E-001", env=agent)
        stamp(self.task_file("T-001"))  # a human approved the task, but not its epic's brief
        self.ergon("check")  # a proposed epic is a fine state to be in
        self.assertIn("EPICS AWAITING APPROVAL (1)", self.ergon("review").stdout)
        self.assertIn("E-001  proposed", self.ergon("board").stdout)
        r = self.ergon("next")
        self.assertNotIn("  T-001  ", r.stdout)
        self.assertIn("left out because epic E-001 is proposed", r.stdout)
        r = self.ergon("dispatch", "--dry-run")
        self.assertNotIn("would run  T-001", r.stdout)
        self.assertIn("skipped  T-001  epic E-001 is proposed", r.stdout)
        r = self.ergon("set", "T-001", "status=doing", check=False, env=agent)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("T-001 can't start: epic E-001 is proposed", r.stderr)
        r = self.ergon("start", "E-001", check=False, env=agent)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("E-001 is proposed", r.stderr)
        r = self.ergon("set", "E-001", "status=open", check=False, env=agent)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("proposed -> open not allowed via set", r.stderr)
        r = self.ergon("approve", "E-001", check=False, env=agent, inp="y\n")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("refused", r.stderr)
        self.assertIn("status: proposed", self.epic_file().read_text())
        # the human approves the brief: the epic opens, and only the brief is approved
        r = approve_epic(self)
        self.assertIn("E-001  epic    Big thing", r.stdout)
        self.assertIn("Goal:", r.stdout)
        self.assertIn("its 1 proposed task(s) aren't approved yet", r.stdout)
        text = self.epic_file().read_text()
        self.assertIn("\nstatus: open\n", text)
        self.assertRegex(text, r"\napproved: Tester \d{4}-\d\d-\d\d\n")
        self.assertEqual(self.status("T-002"), "proposed")
        self.assertIn("  T-001  ", self.ergon("next").stdout)
        self.assertIn("would run  T-001", self.ergon("dispatch", "--dry-run").stdout)
        # on an open epic, approve E-NNN approves its proposed tasks, as before
        r = self.ergon("approve", "E-001", env=clean_env(ERGON_ASK_STDIN="1"), inp="y\n")
        self.assertIn("approved 1", r.stdout)
        self.assertEqual(self.status("T-002"), "ready")
        self.assertIn("approved", [e["event"] for e in history(self.root) if e.get("epic") == "E-001" and not e.get("task")])
        self.ergon("check")

    def test_print_brief_shows_every_non_notes_section(self):
        """T-481: what approving an epic prints covers text above the first heading and any extra
        section (`## Approach`), but not Notes."""
        import contextlib
        import io
        from ergon import gates
        body = "Preamble text.\n\n## Goal\nG.\n\n## Approach\nDo it this way.\n\n## Notes\n- secret note\n"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            gates.print_brief({"_body": body})
        out = buf.getvalue()
        self.assertIn("Preamble text.", out)
        self.assertIn("Approach: Do it this way.", out)
        self.assertIn("Goal: G.", out)
        self.assertNotIn("secret note", out)

    def test_review_card_shows_extra_task_sections(self):
        """T-481: the /review card shows a task's other sections (`## Approach`), not Notes."""
        from unittest import mock
        from ergon import config as C, serve
        for k in ("CONCEPTS", "RUNS"):  # no concept map or runs: the card draws no touch map
            p = mock.patch.object(C, k, Path("/nonexistent") / k, create=True)
            p.start()
            self.addCleanup(p.stop)
        t = {"id": "T-009", "tier": "medium", "title": "x", "status": "proposed", "touches": [],
             "_body": "## What\nx\n\n## Done when\ny\n\n## Approach\nDo it this way.\n\n## Notes\n- secret note\n"}
        card = serve.review_card(t, {t["id"]: t}, [])
        self.assertIn("<h3>Approach</h3>", card)
        self.assertIn("Do it this way.", card)
        self.assertNotIn("secret note", card)

    def test_review_interactive_approves_an_epic_brief(self):
        """T-125: the interactive review walks a proposed epic's brief before its tasks; `a`
        approves the brief alone, as `ergon approve E-NNN` does."""
        self.ergon("new", "epic", "Big thing")
        ef = self.epic_file()
        ef.write_text(ef.read_text().replace("## Goal\n", "## Goal\nShip the big thing.\n", 1))
        self.ergon("new", "task", "Part one", "--tier", "haiku", "--epic", "E-001")
        self.ergon("new", "task", "Loose", "--tier", "sonnet")  # T-002, in no epic
        review_i = lambda *a, inp="": self.ergon("review", "-i", *a, inp=inp, check=False,
                                                 env=clean_env(ERGON_ASK_STDIN="1"))
        r = review_i("--tier", "haiku", inp="q\n")  # a brief has no tier
        self.assertNotIn("epic brief", r.stdout)
        r = review_i("--epic", "E-001", inp="s\nq\n")  # skipping it writes nothing
        self.assertIn("[1/2]  E-001  Big thing  (epic brief, proposed)", r.stdout)
        self.assertIn("Goal: Ship the big thing.", r.stdout)
        self.assertIn("Out of scope:", r.stdout)
        self.assertIn("Constraints:", r.stdout)
        self.assertIn("its 1 proposed task(s) stay proposed", r.stdout)
        self.assertNotIn("Loose", r.stdout)
        self.assertIn("\nstatus: proposed\n", ef.read_text())

        r = review_i(inp="a\ns\ns\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        out = r.stdout
        self.assertLess(out.index("E-001  Big thing  (epic brief"), out.index("title: Part one"))  # brief first
        self.assertIn("[3/3]", out)
        self.assertIn("approved 1  dropped 0  answered 0  skipped 2", out)
        text = ef.read_text()
        self.assertIn("\nstatus: open\n", text)
        self.assertRegex(text, r"\napproved: Tester \d{4}-\d\d-\d\d\n")
        self.assertEqual(self.status("T-001"), "proposed")  # the brief only
        self.assertEqual(self.status("T-002"), "proposed")
        self.assertIn("approved", [e["event"] for e in history(self.root) if e.get("epic") == "E-001" and not e.get("task")])
        r = review_i(inp="q\n")  # an approved brief isn't due again
        self.assertNotIn("epic brief", r.stdout)
        self.assertIn("[1/2]", r.stdout)
        self.ergon("check")

    def test_interactive_walk_rejects_an_epic_brief(self):
        """T-175: `r` on a brief in the interactive walk drops it, as `ergon reject E-NNN` does."""
        self.ergon("new", "epic", "Unwanted")
        self.ergon("new", "task", "Part one", "--tier", "haiku", "--epic", "E-001")
        r = self.ergon("review", "-i", "--epic", "E-001", inp="r\n\nr\nnot now\nq\n", check=False,
                       env=clean_env(ERGON_ASK_STDIN="1"))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("[a]pprove  [r]eject  [e]dit", r.stdout)
        self.assertIn("give a reason", r.stdout)  # an empty reason doesn't drop
        text = self.epic_file().read_text()
        self.assertIn("\nstatus: dropped\n", text)
        self.assertRegex(text, r"Rejected \d{4}-\d\d-\d\d: not now")
        self.assertEqual(self.status("T-001"), "proposed")
        rows = [e for e in history(self.root) if e["event"] == "rejected" and e.get("epic") == "E-001"]
        self.assertEqual((rows[0]["from"], rows[0]["to"], rows[0]["reason"]), ("proposed", "dropped", "not now"))

    def test_interactive_walk_reject_needs_a_reason(self):
        """`r` on a task in the interactive walk drops it only once a reason is given."""
        self.ergon("new", "task", "Maybe", "--tier", "haiku")
        review_i = lambda inp: self.ergon("review", "-i", inp=inp, check=False,
                                          env=clean_env(ERGON_ASK_STDIN="1"))
        r = review_i("r\n\ns\n")  # an empty reason doesn't drop: back to the choices, then skip
        self.assertIn("give a reason", r.stdout)
        self.assertEqual(self.status("T-001"), "proposed")
        self.assertNotIn("Rejected", self.task_file("T-001").read_text())
        r = review_i("r\nnot worth it\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("dropped 1", r.stdout)
        self.assertEqual(self.status("T-001"), "dropped")
        self.assertRegex(self.task_file("T-001").read_text(), r"Rejected \d{4}-\d\d-\d\d: not worth it")
        rows = [e for e in history(self.root) if e["event"] == "rejected"]
        self.assertEqual((rows[0]["task"], rows[0]["reason"]), ("T-001", "not worth it"))

    def test_reject_drops_a_proposed_epic_brief(self):
        """T-126: rejecting a proposed epic's ID drops its brief alone, as approving one approves
        the brief alone; its tasks are then never offered or started. Naming the dropped epic
        again drops its proposed tasks, and on an open epic the ID names its proposed tasks."""
        human = clean_env(ERGON_ASK_STDIN="1")
        agent = clean_env(CLAUDECODE="1")
        self.ergon("new", "epic", "Unwanted", env=agent)
        self.ergon("new", "task", "Part one", "--tier", "haiku", "--category", "chore", "--epic", "E-001", env=agent)
        self.ergon("new", "task", "Part two", "--tier", "haiku", "--category", "chore", "--epic", "E-001", env=agent)
        stamp(self.task_file("T-001"))  # a human approved this task, but not its epic's brief
        r = self.ergon("reject", "E-001", "--reason", "x", check=False, env=agent, inp="y\n")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("refused", r.stderr)
        r = self.ergon("reject", "E-001", check=False, env=human, inp="n\n")  # missing --reason fails before the prompt
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("--reason", r.stderr)
        r = self.ergon("reject", "E-001", "--reason", "x", check=False, env=human, inp="n\n")
        self.assertIn("aborted", r.stderr)
        self.assertIn("aborted", r.stderr)
        self.assertIn("\nstatus: proposed\n", self.epic_file().read_text())

        r = self.ergon("reject", "E-001", "--reason", "not this quarter", env=human, inp="y\n")
        self.assertIn("E-001  epic    Unwanted  (its brief: proposed -> dropped)", r.stdout)
        self.assertIn("Goal:", r.stdout)
        self.assertIn("the brief only: its 1 proposed task(s) stay proposed", r.stdout)  # stated, not done
        self.assertIn("Drop 1 epic brief(s)?", r.stdout)
        self.assertIn("dropped 1 epic brief(s)", r.stdout)
        text = self.epic_file().read_text()
        self.assertIn("\nstatus: dropped\n", text)
        self.assertRegex(text, r"Rejected \d{4}-\d\d-\d\d: not this quarter")
        self.assertEqual(self.status("T-001"), "ready")
        self.assertEqual(self.status("T-002"), "proposed")
        rows = [e for e in history(self.root) if e["event"] == "rejected"]
        self.assertEqual([(e["task"], e["epic"], e["from"], e["to"], e["by"], e["reason"]) for e in rows],
                         [(None, "E-001", "proposed", "dropped", "Tester", "not this quarter")])
        # a dropped epic's tasks aren't offered or started, approved or not
        r = self.ergon("next")
        self.assertNotIn("  T-001  ", r.stdout)
        self.assertIn("left out because epic E-001 is dropped", r.stdout)
        r = self.ergon("dispatch", "--dry-run")
        self.assertNotIn("would run  T-001", r.stdout)
        self.assertIn("skipped  T-001  epic E-001 is dropped", r.stdout)
        r = self.ergon("set", "T-001", "status=doing", check=False, env=agent)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("epic E-001 is dropped", r.stderr)
        self.assertNotIn("EPICS AWAITING APPROVAL", self.ergon("review").stdout)

        # naming the dropped epic again drops its proposed tasks, and leaves the epic as it is
        r = self.ergon("reject", "E-001", "--reason", "x", env=human, inp="y\n")
        self.assertNotIn("epic brief", r.stdout)
        self.assertIn("dropped 1", r.stdout)
        self.assertEqual(self.status("T-002"), "dropped")
        self.assertEqual(self.status("T-001"), "ready")
        self.assertIn("\nstatus: dropped\n", self.epic_file().read_text())

        # on an open epic, its ID names its proposed tasks, as before; the epic stays open
        self.ergon("new", "epic", "Wanted")
        self.ergon("new", "task", "Keep", "--tier", "haiku", "--epic", "E-002")
        approve_epic(self, "E-002")
        r = self.ergon("reject", "E-002", "--reason", "x", env=human, inp="y\n")
        self.assertNotIn("epic brief", r.stdout)
        self.assertIn("dropped 1", r.stdout)
        self.assertEqual(self.status("T-003"), "dropped")
        self.assertIn("\nstatus: open\n", self.epic_file("E-002").read_text())
        r = self.ergon("reject", "E-002", "--reason", "x", check=False, env=human, inp="y\n")
        self.assertIn("nothing in `proposed` or `review`", r.stderr)

        # a proposed brief and a proposed task named together: the prompt names both
        self.ergon("new", "epic", "Also unwanted")
        self.ergon("new", "task", "Loose", "--tier", "sonnet")
        r = self.ergon("reject", "E-003", "T-004", "--reason", "x", env=human, inp="y\n")
        self.assertIn("Drop 1 epic brief(s) and drop 1 proposed?", r.stdout)
        self.assertIn("dropped 1 epic brief(s), dropped 1", r.stdout)
        self.assertIn("\nstatus: dropped\n", self.epic_file("E-003").read_text())
        self.assertEqual(self.status("T-004"), "dropped")
        self.ergon("check")

    def test_epics_from_before_approval_count_as_approved(self):
        # Local mode only (T-124): a stamp can't be verified here, so an open epic with no stamp
        # counts as approved and `check` doesn't report it; the guard stops an agent opening one.
        # In shared mode it is refused until a human approves it (test_shared.py).
        home = self.root / ".ergon/tasks" / "epics" / "E-001-old"
        home.mkdir(parents=True)
        (home / "EPIC.md").write_text("---\nid: E-001\ntitle: Old\nstatus: open\ncreated: 2026-01-01\n---\n\n## Goal\nG\n")
        self.ergon("new", "task", "Part", "--tier", "haiku", "--epic", "E-001")
        stamp(self.task_file("T-001"))
        r = self.ergon("check")
        self.assertNotIn("E-001", r.stdout)
        self.assertIn("  T-001  ", self.ergon("next").stdout)
        self.assertIn("would run  T-001", self.ergon("dispatch", "--dry-run").stdout)
        # naming the epic approves its proposed tasks: its brief isn't due again
        self.ergon("new", "task", "Another", "--tier", "haiku", "--epic", "E-001")
        r = self.ergon("approve", "E-001", env=clean_env(ERGON_ASK_STDIN="1"), inp="y\n")
        self.assertIn("approved 1", r.stdout)
        self.assertNotIn("its brief", r.stdout)
        self.assertIn("status: ready", self.task_file("T-002").read_text())
        self.assertIn("\nstatus: open\n", (home / "EPIC.md").read_text())
        self.assertNotIn("approved:", (home / "EPIC.md").read_text())

    def test_guard_refuses_agent_edits_of_an_epics_breakdown(self):
        self.ergon("new", "epic", "Big thing")
        ef = self.epic_file()
        f = str(ef)
        refused = "an epic's `breakdown:` is dispatch's claim"
        claim = "breakdown: 2999-01-01T00:00:00 x"
        why = self.guard("Edit", {"file_path": f, "old_string": "status: proposed",
                                  "new_string": f"status: proposed\n{claim}"})
        self.assertIn(refused, why or "")
        why = self.guard("Write", {"file_path": f, "content": ef.read_text().replace("\n---\n", f"\n{claim}\n---\n", 1)})
        self.assertIn(refused, why or "")
        ef.write_text(ef.read_text().replace("\n---\n", f"\n{claim}\n---\n", 1))
        for new in ("breakdown: 2999-01-02", "breakdown:", ""):
            why = self.guard("Edit", {"file_path": f, "old_string": claim, "new_string": new})
            self.assertIn(refused, why or "", new)
        self.assertIsNone(self.guard("Edit", {"file_path": f, "old_string": "## Goal\n", "new_string": "## Goal\nShip.\n"}))
        # from the shell, the epics dir is already off limits
        self.assertIn("don't write task files", self.guard("Bash", {"command": f"echo 'breakdown: x' >> {f}"}) or "")

    def test_guard_refuses_forged_or_rewritten_notes_in_an_epic(self):
        """T-477: an epic's Notes take the same rules as a task's (test_tasks.notes_guard_cases)."""
        from test_tasks import FORGED_NOTES, notes_guard_cases
        self.ergon("new", "epic", "Big thing")
        ef = self.epic_file()
        # an epic with no Notes yet: adding the section with a forged line is refused, an own one passes
        add = {"file_path": str(ef), "old_string": "## Goal\n"}
        why = self.guard("Edit", {**add, "new_string": f"## Goal\n\n## Notes\n{FORGED_NOTES[2]}\n\n## Goal 2\n"})
        self.assertIn("this adds a Notes line as `review`", why or "")
        self.assertIsNone(self.guard("Write", {"file_path": str(ef), "content": ef.read_text().rstrip("\n")
                                               + "\n\n## Notes\n- 2026-12-03 audit: x\n"}))
        ef.write_text(ef.read_text().rstrip("\n") + "\n\n## Notes\n- 2026-12-01 question: which host? [options: a | b]\n")
        notes_guard_cases(self, ef, ("## Goal\n", "## Goal\nShip.\n"))
        approve_epic(self)  # an open epic: the same
        notes_guard_cases(self, ef, None)

    def test_guard_refuses_agent_edits_of_an_epics_status_and_stamp(self):
        self.ergon("new", "epic", "Big thing")
        f = str(self.epic_file())
        why = self.guard("Edit", {"file_path": f, "old_string": "status: proposed", "new_string": "status: open"})
        self.assertIn("an epic leaves `proposed` only by a human's `ergon approve E-NNN`", why)
        why = self.guard("Edit", {"file_path": f, "old_string": "approved:", "new_string": "approved: Tester 2026-01-01"})
        self.assertIn("`approved:` is written by a human only", why)
        self.assertIsNone(self.guard("Edit", {"file_path": f, "old_string": "## Goal\n", "new_string": "## Goal\nShip.\n"}))
        approve_epic(self)
        why = self.guard("Edit", {"file_path": f, "old_string": "status: open", "new_string": "status: dropped"})
        self.assertIn("change status with `ergon set", why)
        # a new epic file can't be written open (it would count as approved), only proposed
        new = str(self.root / ".ergon/tasks" / "epics" / "E-002-x" / "EPIC.md")
        body = "---\nid: E-002\ntitle: X\nstatus: {}\ncreated: 2026-01-01\n---\n"
        self.assertIn("ergon approve E-NNN", self.guard("Write", {"file_path": new, "content": body.format("open")}))
        self.assertIsNone(self.guard("Write", {"file_path": new, "content": body.format("proposed")}))
        flat = str(self.root / ".ergon/tasks" / "epics" / "E-002-x.md")  # `ergon tidy` would file it as EPIC.md
        self.assertIn("ergon approve E-NNN", self.guard("Write", {"file_path": flat, "content": body.format("open")}))


class TestBreakdown(DispatchProject):
    """An approved epic with no tasks is broken down headlessly into proposed tasks (T-099)."""
    config = DispatchProject.config + '''
        [[protect]]
        touches = ["server/auth/**"]
        min_tier = "opus"
        note = "keys"
    '''

    def setUp(self):
        super().setUp()
        self.seen = Path(self.tmp.name) / "breakdown.jsonl"
        self.env["FAKE_BREAKDOWN_SEEN"] = str(self.seen)
        self.env["FAKE_BREAKDOWN"] = BREAKDOWN_REPLY

    def new_epic(self, goal="Ship widgets end to end.", why="Customers can't see their widgets today",
                 when_done="- GET /widgets lists a customer's widgets"):
        flags = (["--why", why] if why else []) + (["--when-done", when_done] if when_done else [])
        self.ergon("new", "epic", "Widgets", *flags)
        f = next((self.root / ".ergon/tasks" / "epics").glob("E-001-*/EPIC.md"))
        f.write_text(f.read_text().replace("## Goal\n", f"## Goal\n{goal}\n"))
        return f

    def calls(self):
        return [json.loads(l) for l in self.seen.read_text().splitlines()] if self.seen.exists() else []

    def field(self, tid, key):
        return re.search(rf"^{key}:[ \t]*(.*)$", self.task_file(tid).read_text(), re.M).group(1)

    def test_ctrl_c_during_the_call_exits_on_one_line_and_kills_claude(self):
        """T-309: Ctrl-C while `claude -p` runs prints no traceback, exits non-zero with one
        `interrupted` line, and kills the call (it runs in its own session, so Ctrl-C can't reach
        it). Nothing is left half-done: no run log, no history row, no task filed."""
        from ergon import history
        self.new_epic()
        approve_epic(self)
        pidfile = Path(self.tmp.name) / "claude.pid"
        fake = Path(self.tmp.name) / "bin" / "claude"
        fake.write_text(f"#!{sys.executable}\nimport os, time\n"
                        f"open({str(pidfile)!r}, 'w').write(str(os.getpid()))\ntime.sleep(60)\n")
        # T-718: a suite started in the background (`cmd &` in a non-interactive shell) has SIGINT
        # ignored, and Python keeps an inherited ignore. ergon then never sees the Ctrl-C, the fake
        # claude sleeps its 60 s, and ergon exits 1 with an empty stderr. Reset SIGINT in the child.
        p = subprocess.Popen([sys.executable, str(ERGON), "breakdown", "E-001"], cwd=self.root, env=self.env,
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                             preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
        # T-431: generous bounds, as the suite can run beside another busy one; the waits end as soon as
        # the fake claude has started or ergon has exited, so a fast machine pays nothing for them
        deadline = time.monotonic() + 60
        while not (pidfile.exists() and pidfile.read_text()) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(pidfile.exists(), "the fake claude never started")
        child = int(pidfile.read_text())
        # T-434: the fake can write its pid while ergon is still between Popen() and the try in
        # runner.run_proc (a loaded machine preempts it there). A SIGINT in that gap leaves the child
        # running with the pipes open, so communicate() hangs. Give ergon time to reach communicate().
        time.sleep(1)
        p.send_signal(signal.SIGINT)
        out, err = p.communicate(timeout=60)
        self.assertNotEqual(p.returncode, 0)
        self.assertNotIn("Traceback", err)
        self.assertEqual(err.strip(), "ergon breakdown: interrupted", err)
        with self.assertRaises(OSError):  # killed and reaped by ergon, not left running on its own
            os.kill(child, 0)
        state = self.root / ".ergon/tasks" / "runs"
        self.assertFalse([r for r in history.read(state / "history.jsonl") if r["event"] == "breakdown"])
        self.assertFalse(list((state / "breakdown").glob("*")))
        self.assertFalse(list((self.root / ".ergon/tasks" / "items").rglob("T-*.md")))

    def test_breakdown_prompt_lists_the_uses_links_only_when_the_map_has_them(self):
        """T-697: with `uses` in the map, the prompt says to give a user's task a `depends:` on the used one."""
        parts = ('[[concern]]\nid = "model"\n'
                 '[[component]]\nid = "model.tasks"\nconcern = "model"\nfiles = ["a.py"]\nterms = ["task"]\n'
                 '[[component]]\nid = "ui.board"\nconcern = "model"\nfiles = ["b.py"]\nterms = ["board"]\n')
        toml = self.root / ".ergon/config.toml"
        toml.write_text('concepts = ".ergon/concepts.toml"\n' + toml.read_text())
        self.new_epic()
        approve_epic(self)
        heading = "Some components use others."
        for uses, linked in (('uses = ["model.tasks"]\n', True), ("", False)):
            (self.root / ".ergon/concepts.toml").write_text(parts + uses)
            sh("git", "add", "-A", cwd=self.root)
            sh("git", "commit", "-qm", "map", cwd=self.root)
            before = {f: f.read_text() for f in (self.root / ".ergon/tasks" / "items").rglob("T-*.md")}
            self.ergon("breakdown", "E-001")
            self.assertEqual({f: f.read_text() for f in before}, before)  # it never edits an existing task
            prompt = self.calls()[-1]["prompt"]
            self.assertEqual(heading in prompt, linked, prompt)
            self.assertEqual("- ui.board uses model.tasks\n" in prompt, linked, prompt)

    def test_approved_empty_epic_gets_proposed_tasks_once(self):
        self.new_epic()
        approve_epic(self)
        dry = self.ergon("dispatch", "--dry-run", "--budget", "2%").stdout
        self.assertIn("would run  breakdown E-001  opus, read-only in the main checkout, "
                      "one call  Widgets", dry)
        out = self.ergon("dispatch", "--budget", "2%").stdout
        self.assertEqual(len(self.calls()), 1, out)
        call = self.calls()[0]
        self.assertEqual(os.path.realpath(call["cwd"]), os.path.realpath(self.root))  # the main checkout
        argv = call["argv"]
        self.assertEqual(argv[argv.index("--agent") + 1], "task-breakdown")
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "dontAsk")
        allowed = argv[argv.index("--allowedTools") + 1].split(",")
        self.assertIn("Read", allowed)
        self.assertIn("Bash(git log:*)", allowed)
        self.assertFalse([a for a in allowed if a in ("Edit", "Write", "Bash")], allowed)
        self.assertIn("Write", argv[argv.index("--disallowedTools") + 1].split(","))
        self.assertNotIn("--max-budget-usd", argv)
        agent = json.loads(argv[argv.index("--agents") + 1])["task-breakdown"]
        self.assertEqual((agent["model"], agent["tools"]), ("claude-opus-5-5", ["Read", "Grep", "Glob", "Bash"]))
        self.assertIn("Ship widgets end to end.", call["prompt"])  # the brief
        self.assertIn("Never touch prod.", call["prompt"])  # the worker rules
        self.assertIn("- server/auth/**: hard+ (keys)", call["prompt"])  # [[protect]]
        # three good blocks, depends resolved from block numbers to the IDs they got
        for tid, title, tier in (("T-001", "Add the schema", "easy"), ("T-002", "Read widgets in the API", "medium"),
                                 ("T-003", "Sign widget exports", "hard")):
            text = self.task_file(tid).read_text()
            self.assertIn(f"\ntitle: {title}\n", text)
            self.assertIn(f"\ntier: {tier}\n", text)
            self.assertIn("\nstatus: proposed\n", text)
            self.assertIn("\nepic: E-001\n", text)
            self.assertIn("\nsource: breakdown E-001\n", text)
            self.assertIn("\napproved:\n", text)
            self.assertEqual(self.task_file(tid).parent.name, self.new_epic_dir())
        self.assertEqual(self.field("T-001", "depends"), "[]")
        self.assertEqual(self.field("T-002", "depends"), "[T-001]")
        self.assertEqual(self.field("T-003", "depends"), "[T-001, T-002]")
        self.assertEqual(self.field("T-003", "touches"), "[server/auth/sign.py, api/export.py]")
        self.assertEqual(self.field("T-002", "tier_why"), "one subsystem, has to run its tests")
        text = self.task_file("T-002").read_text()
        self.assertIn("## What\nServe the table from api/widgets.py.\n", text)
        self.assertIn("## Done when\n- GET /widgets returns the rows\n", text)
        self.assertIn("## Notes\nKeep it small.\n", text)
        self.assertEqual(self.field("T-002", "category"), "chore")
        self.assertNotIn("## Options", text)
        text = self.task_file("T-003").read_text()
        self.assertEqual(self.field("T-003", "category"), "feature")
        self.assertIn("## Options\nCrux: where the signing key lives\n- minimal: sign with the account key\n"
                      "  Optimizes for: the fewest moving parts\n", text)  # LENSES order, not the order written
        self.assertLess(text.index("- minimal:"), text.index("- durable:"))
        self.assertNotIn("(recommended)", text)
        # the rest are refused with a warning, never repaired
        self.assertEqual(len(list((self.root / ".ergon/tasks").rglob("T-*.md"))), 3)
        self.assertIn("warning: breakdown E-001 block 4 refused (Rotate the signing key): touches "
                      "server/auth/keys.py (protect server/auth/**) needs tier hard+, is medium", out)
        self.assertIn("block 5 refused (Announce the rotation): depends on block 4, which was refused", out)
        self.assertIn("block 6 refused (Something vague): empty or missing `## Done when`", out)
        self.assertIn("block 7 refused (Guess the owner): unknown field `owner:`", out)
        self.assertIn("block 8 refused (Cut off mid-block): no END TASK line", out)
        self.assertIn("1 breakdown(s), 5h <1%, 7d <1%: 3 task(s) proposed (T-001, T-002, T-003), 5 block(s) refused", out)
        row = [r for r in history(self.root) if r["event"] == "breakdown"]
        self.assertEqual(len(row), 1)
        row = row[0]
        self.assertEqual((row["epic"], row["task"], row["by"], row["verdict"], row["cost"]),
                         ("E-001", None, "dispatch", "done", 0.05))
        self.assertEqual(row["filed"], ["T-001", "T-002", "T-003"])
        self.assertEqual(len(row["refused"]), 5)
        self.assertTrue((self.root / row["log"]).exists())
        created = [r for r in history(self.root) if r["event"] == "created" and r.get("by") == "breakdown"]
        self.assertEqual([r["task"] for r in created], ["T-001", "T-002", "T-003"])
        self.ergon("check")
        # a second dispatch doesn't break it down again: the epic has tasks now
        self.assertNotIn("breakdown", self.ergon("dispatch", "--dry-run").stdout)
        self.ergon("dispatch")
        self.assertEqual(len(self.calls()), 1)

    def test_parse_blocks_refuses_what_it_cannot_file_as_is(self):
        from ergon import breakdown as D
        head = "TASK: T\ntier: easy\ntier_why: w\ntouches:\ndepends:\n"
        got = D.parse_blocks(head + "## What\n# Big\nx\n## Done when\n- y\nEND TASK\n"
                             + head + "## What\n### fine\nx\n## Done when\n- y\nEND TASK\n"
                             + head + "## Scope\nx\nEND TASK\n"
                             + head + "## What\nx\n## What\ny\nEND TASK\n")
        self.assertEqual([n for n, _, _ in got], [1, 2, 3, 4])
        self.assertIn("a `# ` heading", got[0][2])
        self.assertIsNone(got[1][2])
        self.assertEqual(got[1][1]["what"], "### fine\nx")
        self.assertIn("unknown section `## Scope`", got[2][2])
        self.assertIn("two `## What` sections", got[3][2])
        self.assertEqual(got[0][1]["title"], "T")

    def test_commands_section_is_only_for_human_blocks(self):
        from ergon import breakdown as D
        head = "TASK: T\ntier: {}\ntier_why: w\ncategory: chore\ntouches:\ndepends:\n## What\nx\n## Done when\ny\n"
        def check(tier, commands):
            _, fields, why = D.parse_blocks(head.format(tier) + commands + "END TASK\n")[0]
            return why or D.check_block(1, fields, {}, {}, set())
        self.assertIn("missing `## Commands`", check("human", ""))
        self.assertIn("only for human", check("easy", "## Commands\nNo command applies.\n"))
        self.assertIsNone(check("human", "## Commands\nNo command applies.\n"))

    def test_feature_blocks_need_a_valid_lens_section_and_a_known_category(self):
        from ergon import breakdown as D
        head = "TASK: T\ntier: easy\ntier_why: w\n%stouches:\ndepends:\n## What\nx\n## Done when\n- y\n"
        good = LENS_OPTIONS
        swap = lambda a, b: good.replace(a, b)
        short_lens = lambda: good[:good.index("- durable")] + "- durable: x\n  Optimizes for: a\n  Gives up: b\n  Regret if: c\n"
        replies = [head % "category: feature\n" + good,
                   head % "category: feature\n" + swap("how much", "we recommend how much"),
                   head % "category: feature\n" + swap("- durable:", "- minimal:"),
                   head % "category: feature\n" + swap("  Gives up: reuse later\n", ""),
                   head % "category: feature\n" + short_lens(),
                   head % "category: feature\n" + swap("Crux: how much to build now\n", ""),
                   head % "category: feature\n" + "## Options\n1. a\n2. b\n",
                   head % "category: feature\n",
                   head % "category: chore\n",
                   head % "category: bugfix\n" + "## Options\nsome prose\n",
                   head % "category: epic\n" + good,
                   head % "category: feature\n" + good + "Chosen: 1 by me 2026-01-01\n",
                   head % "category: feature\nsingle: one caller, so one helper is the only variant\n",
                   head % "category: feature\nsingle: one caller\n" + good,
                   head % "category: feature\nsingle:\n",
                   head % "category: feature\nsingle: see #12\n",
                   head % "category: feature\n" + good.replace("- defer:", "- risk:")]
        got = D.parse_blocks("".join(r + "END TASK\n" for r in replies))
        why = [w or D.check_block(n, f, {}, {}, set()) for n, f, w in got]
        self.assertIsNone(why[0])
        for i, word in ((1, "recommendation wording"), (2, "more than once"), (3, "has no Gives up"),
                        (4, "under half the median"), (5, "no `Crux:` line"), (6, "old numbered list"),
                        (7, "a feature block needs a `single:` line"), (9, "not in lens format"),
                        (10, "category 'epic' not in"), (11, "`Chosen:` line"), (13, "not both"),
                        (14, "`single:` has no text")):
            self.assertIn(word, why[i] or "", i)
        self.assertIsNone(why[15])  # T-544: `#` in a `single:` is kept, render quotes it
        self.assertIsNone(why[8])  # a chore may leave it out
        self.assertIsNone(why[12])  # T-349: one variant, said why, and no options
        self.assertEqual(got[12][1]["_single"], "one caller, so one helper is the only variant")
        self.assertIsNone(why[16])  # no `defer` needed

    def test_breakdown_agent_is_told_every_block_refusal_rule(self):
        """T-308: each reason a TASK block can be refused for is named in the breakdown agent's
        instructions, so blocks pass the first time. A new refusal reason fails this test until
        it is mapped here to the words that state it in agents/task-breakdown.md."""
        import ast, inspect
        from ergon import breakdown as D, tasks as T
        md = (ERGON.parent / "agents" / "task-breakdown.md").read_text()
        self.assertIn(f"at most {D.BLOCK_TITLE_MAX} characters", md)
        self.assertIn(f"At most {D.BREAKDOWN_MAX} blocks", md)
        self.assertIn(f"title over {D.BLOCK_TITLE_MAX} characters", D.BREAKDOWN_PROMPT.format_map(
            {k: "" for k in ("eid", "home", "again", "path", "brief", "rules", "policies", "protect", "companions",
                             "uses", "existing", "max", "rule")} | {"title_max": D.BLOCK_TITLE_MAX, "block": D.BLOCK_FORMAT}))
        # leading text of a refusal reason -> words in the instructions that state the rule
        rules = {
            "no END TASK line": "`END TASK` line",
            "past the first": "At most 30 blocks",
            "a `# ` heading": "single-`#` heading",
            "unknown section": "only `## What`, `## Done when`, `## Options` and `## Notes`",
            "two `## ": "each at most once",
            "a line before `## What`": "No other text sits before `## What`",
            "unknown field": "only `tier:`, `tier_why:`, `effort:`, `category:`, `single:`, `touches:` and `depends:`",
            "`{}:` given twice": "each once",
            "no title": "has a title",
            "title is": "at most 120 characters",
            "no `{}:` line": "Include the required fields",
            "tier {} not in": "one of `easy`, `medium`, `hard`, `human`",
            "empty tier_why": "`tier_why:` is not empty",
            "tier_why would not survive": "isn't wrapped in `[...]`",
            "effort must be a level name": "a lowercase effort level name",
            "empty or missing `## What`": "both there and not empty",
            "empty or missing `## Done when`": "both there and not empty",
            "empty or missing `## Commands`": "A human task must have `## Commands`",
            "`## Commands` is only for human tasks": "Other tiers must not have `## Commands`",
            "category {} not in": "one of `feature`, `bugfix`, `refactor`, `chore`",
            "`## Options` has a `Chosen:`": "no `Chosen:` line",
            "`## Options` is not in lens format": "no numbered list",
            "`## Options`: {}": "`## Options` (rule 6)",
            "a feature block needs": "a feature block with no `## Options` has one",
            "a block with `## Options` has a `single:`": "a block with `## Options` never does",
            # tasks.single_problems (T-349)
            "`single:` has no text": "one line of text on why no second variant meets the rule",
            "a touches: entry": "entries hold no `[`, `]` or `#`",
            "<protect>": "not below a `[[protect]]` minimum",
            "depends on block {}, which isn't an earlier": "earlier block numbers",
            "depends on block {}, which was refused": "every block that depends on it",
            "depends on block {}, which doesn't exist": "no block that doesn't exist",
            "depends on {}, which doesn't exist": "existing T-NNN IDs",
            "depends on {}, which is dropped": "that aren't dropped",
            "depends: {} is neither": "nothing else",
            # lens_problems
            "no `Crux:` line": "a non-empty `Crux:` line",
            "{} option(s)": "2 to 4 options",
            "unknown lens": "each a known lens used once",
            "the {} lens more than once": "each a known lens used once",
            "the {} option has no": "non-empty `Optimizes for:`, `Gives up:` and `Regret if:` lines",
            "the {} option is under half": "under half the median option's length",
            "{} uses recommendation wording": "no wording that marks one as the pick",
            # the optional fact fields (T-319), which a breakdown is asked for (T-321)
            "the crux's `{}:` line has no text": "`Settled by:` label is never written with no text",
            "the {} option has {} with no text": "a fact field or `Settled by:` label is never written with no text",
            "the {} option's `Combines with:`": "no `Combines with:` line",
            "the {} option has {}, which is no longer filed": "no `Combines with:` line",
            "the {} option's `Precedent:`": "a `Precedent:` `path:line` is a file and line in the checkout",
            "the {} option's `{}:` doesn't start with a measure": "a `Size:` starts with a count",
        }

        def lead(node):
            """The leading text of each reason node may give ({} for an interpolated value)."""
            if isinstance(node, ast.IfExp):
                return lead(node.body) + lead(node.orelse)
            if isinstance(node, ast.Tuple):
                node = node.elts[-1]
            while isinstance(node, ast.BinOp):
                node = node.left
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                return [node.value]
            if isinstance(node, ast.JoinedStr):
                return ["".join(v.value if isinstance(v, ast.Constant) else "{}" for v in node.values)]
            if isinstance(node, ast.Subscript):
                return ["<protect>"]  # check_block's `return why[0]` from protect_problems
            return []

        def names(t):
            return [x for e in t.elts for x in names(e)] if isinstance(t, ast.Tuple) else [getattr(t, "id", "")]

        reasons = set()
        for fn in (D.parse_blocks, D.parse_block, D.check_block, D.file_blocks, T.lens_problems,
                   T.precedent_problems, T.single_problems):
            tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
            for node in ast.walk(tree):
                val = None
                if isinstance(node, ast.Return) and node.value is not None:
                    val = node.value
                elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                      and node.func.attr == "append" and getattr(node.func.value, "id", "") == "out" and node.args):
                    val = node.args[0]
                elif isinstance(node, ast.Assign) and any("why" in names(t) for t in node.targets):
                    val = node.value
                if val is not None:
                    reasons.update(lead(val))
        reasons = {r for r in reasons if r.strip()}
        for r in sorted(reasons):
            key = next((k for k in rules if r.startswith(k)), None)
            self.assertIsNotNone(key, f"refusal reason {r!r} isn't mapped to a rule in agents/task-breakdown.md")
            if rules[key]:
                self.assertIn(rules[key], md, r)
        for k in ("title is", "no END TASK line", "past the first", "<protect>", "{} uses recommendation wording"):
            self.assertTrue(any(r.startswith(k) for r in reasons), k)  # the extraction still finds them

    def test_breakdown_files_fact_fields_and_refuses_one_that_recommends(self):
        """T-321: a block's fact fields are filed with its options; recommendation wording in one refuses the block."""
        self.new_epic()
        approve_epic(self)
        blk = "TASK: %s\ntier: easy\ntier_why: w\ncategory: feature\ntouches:\ndepends:\n## What\nx\n## Done when\n- y\n%sEND TASK\n"
        facts = LENS_OPTIONS.replace("Crux: how much to build now\n",
                                     "Crux: how much to build now\n  Settled by: whether a second caller is planned\n").replace(
            "  Regret if: a second caller shows up\n",
            "  Regret if: a second caller shows up\n  Checked: git grep found one caller\n  Assumes: one caller\n")
        self.env["FAKE_BREAKDOWN"] = (blk % ("Facts", facts)
                                      + blk % ("Pushy", facts.replace("found one caller", "found the preferred caller"))
                                      + "RESULT: done\n")
        out = self.ergon("breakdown", "E-001").stdout
        self.assertIn("block 2 refused (Pushy): `## Options`: the minimal option uses recommendation wording (preferred)", out)
        text = self.task_file("T-001").read_text()
        self.assertIn("Crux: how much to build now\n  Settled by: whether a second caller is planned\n- minimal:", text)
        self.assertIn("  Regret if: a second caller shows up\n  Assumes: one caller\n  Checked: git grep found one caller\n"
                      "- durable:", text)
        self.assertEqual(len(list((self.root / ".ergon/tasks").rglob("T-*.md"))), 1)
        self.ergon("check")

    def test_every_prompt_states_the_smallest_thing_rule(self):
        """T-349: the worker, breakdown, learn and reviewer prompts, the agent files, the guide, the docs
        pages and `new task --help` state the rule and that options come only when two or more variants meet
        it; none still asks for options on every feature, or for a `defer` option."""
        from ergon import breakdown as B, learn as L, prompts as D, tasks as T
        self.assertEqual(D.SMALLEST_RULE, T.SMALLEST_RULE)
        flat = lambda x: " ".join(x.split())
        texts = {"FOUND_CLAUSE": D.FOUND_CLAUSE, "WORKER_PROMPT": D.WORKER_PROMPT,
                 "BREAKDOWN_PROMPT": B.BREAKDOWN_PROMPT.replace("{rule}", D.SMALLEST_RULE),
                 "learn PROMPT": L.PROMPT.replace("{rule}", T.SMALLEST_RULE),
                 "SKILL.md": skill_docs(),
                 "docs/options.md": (ERGON.parent / "docs" / "options.md").read_text(),
                 "docs/importing.md": (ERGON.parent / "docs" / "importing.md").read_text(),
                 "new --help": self.ergon("new", "--help").stdout}
        for a in ("easy", "medium", "hard", "breakdown"):
            texts[a] = (ERGON.parent / "agents" / f"task-{a}.md").read_text()
        for name, text in texts.items():
            with self.subTest(name):
                text = flat(text)
                self.assertIn(T.SMALLEST_RULE, text)
                self.assertRegex(text, r"(?:two|2) or more (?:variants|checks) meet")
                for old in ("never files one fixed approach", "one of them `defer`", "A feature needs a `CRUX",
                            "a feature needs a `CRUX", "A feature block needs an `## Options`",
                            "needs --crux and well-formed options"):
                    self.assertNotIn(old, text)
        for name in ("FOUND_CLAUSE", "easy", "medium", "hard", "SKILL.md", "docs/importing.md"):
            self.assertIn("SINGLE: <why no second variant meets the rule>", flat(texts[name]), name)
        for name in ("WORKER_PROMPT", "easy", "medium", "hard"):  # workers building a feature state its invariants
            self.assertIn("state the invariants the change relies on, in the code", flat(texts[name]), name)
        self.assertIn("single:", texts["breakdown"])
        self.assertIn('"single"', texts["learn PROMPT"])
        self.assertIn("--single", texts["new --help"])

    def test_prompts_name_the_fact_fields(self):
        """T-321: the worker, breakdown and reviewer prompts name every fact field, say they are
        optional and ask for `Checked:` to record a check the agent ran."""
        from ergon import breakdown as B, prompts as D, review as R, tasks as T
        labels = [label for _, label in T.FILED_FACT_FIELDS]
        self.assertIn(", ".join(f"`{l}`" for l in labels), D.FOUND_CLAUSE)  # written out, in table order
        self.assertIn(", ".join(labels), R.REVIEW_FOUND)
        texts = {"FOUND_CLAUSE": D.FOUND_CLAUSE, "BREAKDOWN_PROMPT": B.BREAKDOWN_PROMPT, "REVIEW_FOUND": R.REVIEW_FOUND}
        for a in ("easy", "medium", "hard", "breakdown"):
            texts[a] = (ERGON.parent / "agents" / f"task-{a}.md").read_text()
        for name, text in texts.items():
            with self.subTest(name):
                for l in labels + ["Settled by"] * (name != "REVIEW_FOUND"):
                    self.assertIn(l, text)
                self.assertNotIn("Combines with", text.replace("`Combines with:` line", ""))  # T-706: only refused
                self.assertIn("optional", text)
                self.assertRegex(text, r"`Checked:` (?:what you ran|as a check the worker ran)")
                self.assertNotIn("recommend", text.lower())
        # T-398: the FOUND and breakdown prompts say how to write a Checked: (as task-medium.md does)
        # T-399: the breakdown agent file says it too, alongside the other agent files
        for name in ("FOUND_CLAUSE", "BREAKDOWN_PROMPT", "breakdown"):
            with self.subTest(name):
                self.assertIn("put the command in backticks or give the `file:line` you read", texts[name])

    def test_breakdown_refuses_a_one_option_feature_and_files_the_rest(self):
        self.new_epic()
        approve_epic(self)
        blk = "TASK: %s\ntier: easy\ntier_why: w\ncategory: %s\ntouches:\ndepends:\n## What\nx\n## Done when\n- y\n%sEND TASK\n"
        self.env["FAKE_BREAKDOWN"] = (blk % ("Two", "feature", LENS_OPTIONS) + blk % ("One", "feature", "## Options\n1. a\n")
                                      + blk % ("Plain", "chore", "") + blk % ("Odd", "wish", "") + "RESULT: done\n")
        out = self.ergon("breakdown", "E-001").stdout
        self.assertIn("block 2 refused (One): `## Options` is not in lens format", out)
        self.assertIn("block 4 refused (Odd): category 'wish' not in", out)
        self.assertIn("## Options\nCrux: how much to build now\n- minimal:", self.task_file("T-001").read_text())
        self.assertNotIn("## Options", self.task_file("T-002").read_text())
        self.assertEqual(len(list((self.root / ".ergon/tasks").rglob("T-*.md"))), 2)
        self.ergon("check")

    def test_breakdown_refuses_a_block_whose_precedent_isnt_there(self):
        """T-320: a Precedent's path:line is checked when the block is filed; the other blocks file as usual."""
        self.new_epic()
        approve_epic(self)
        blk = "TASK: %s\ntier: easy\ntier_why: w\ncategory: feature\ntouches:\ndepends:\n## What\nx\n## Done when\n- y\n%sEND TASK\n"
        cite = lambda where: LENS_OPTIONS.replace("  Regret if: a second caller shows up\n",
                                                  f"  Regret if: a second caller shows up\n  Precedent: {where}\n")
        self.env["FAKE_BREAKDOWN"] = (blk % ("Made up", cite("ergon/approve.py:88")) + blk % ("Too far", cite("README.md:9"))
                                      + blk % ("Real", cite("README.md:1, as the readme greets")) + "RESULT: done\n")
        out = self.ergon("breakdown", "E-001").stdout
        self.assertIn("block 1 refused (Made up): `## Options`: the minimal option's `Precedent:` names "
                      "ergon/approve.py:88, and there is no such file", out)
        self.assertIn("block 2 refused (Too far): `## Options`: the minimal option's `Precedent:` names "
                      "README.md:9, which is past the file's end (it has 1 lines)", out)
        self.assertIn("Precedent: README.md:1, as the readme greets", self.task_file("T-001").read_text())
        self.assertEqual(len(list((self.root / ".ergon/tasks").rglob("T-*.md"))), 1)

    def new_epic_dir(self):
        return next((self.root / ".ergon/tasks" / "epics").glob("E-001-*")).name

    def test_proposed_epic_is_never_broken_down(self):
        self.new_epic()
        dry = self.ergon("dispatch", "--dry-run").stdout
        self.assertNotIn("breakdown", dry)
        self.assertIn("nothing to dispatch", dry)
        self.ergon("dispatch")
        r = self.ergon("breakdown", "E-001", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("refused: epic E-001 is proposed", r.stderr)
        self.assertEqual(self.calls(), [])
        self.assertEqual(list((self.root / ".ergon/tasks").rglob("T-*.md")), [])
        self.assertFalse([r for r in history(self.root) if r["event"] == "breakdown"])
        # once a human approves the brief, it is broken down; the cap's estimate counts the call
        approve_epic(self)
        dry = self.ergon("dispatch", "--dry-run", "--budget", "2%", "--budget-total", "10%").stdout
        self.assertIn("would run  breakdown E-001", dry)
        self.assertIn("estimated at most 1 call for 0 task(s) and 1 breakdown(s)", dry)
        self.assertNotIn("breakdown", self.ergon("dispatch", "--dry-run", "--tier", "haiku").stdout)
        self.assertNotIn("breakdown", self.ergon("dispatch", "--dry-run", "--epic", "E-009").stdout)

    def test_empty_why_files_nothing_even_on_done(self):
        """T-288: an epic with an empty Why gets no tasks from a reply full of TASK blocks; the
        verdict is blocked, the reason names Why, and the history row records what was asked."""
        self.new_epic(why=None)
        approve_epic(self)
        out = self.ergon("dispatch").stdout
        self.assertEqual(list((self.root / ".ergon/tasks").rglob("T-*.md")), [])
        self.assertIn("breakdown E-001 blocked: the brief's Why is empty; nothing filed", out)
        row = [r for r in history(self.root) if r["event"] == "breakdown"][-1]
        self.assertEqual(row["verdict"], "blocked")
        self.assertIn("Why", row["reason"])
        self.assertNotIn("When it's done", row["reason"])
        self.assertEqual(row["asked"], ["Why"])
        self.assertEqual(row["filed"], [])
        prompt = self.calls()[0]["prompt"]
        self.assertIn("If either is empty", prompt)
        self.assertIn('make every "When it\'s done" item true', prompt)

    def test_asking_breakdown_shows_each_question_with_its_suggestions(self):
        """T-288: a blocked reply's QUESTION: / OPTIONS: lines reach `ergon breakdown`'s output, the
        history row (whole, with their suggestions) and the epic's serve page."""
        f = self.new_epic(why=None, when_done=None)
        f.write_text(f.read_text().replace("## Why\n", "## Why\n   \n\n"))  # whitespace only is empty
        approve_epic(self)
        self.env["FAKE_BREAKDOWN"] = (
            "The brief has no Why and no When it's done.\n\n"
            "QUESTION: Why do you want widgets?\n"
            "OPTIONS: Customers can't find their widgets | Support answers widget questions by hand\n"
            "QUESTION: What will be true when it's done?\n"
            "OPTIONS: GET /widgets lists a customer's widgets | the widgets page loads in under a second | "
            "support gets no widget tickets for a week\n"
            "RESULT: blocked — the brief's Why and When it's done are empty\n")
        r = self.ergon("breakdown", "E-001", check=False)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        out = r.stdout
        self.assertIn("breakdown E-001  blocked: 0 proposed, 0 refused", out)
        self.assertIn("the brief's Why and When it's done are empty", out)
        self.assertIn("empty in the brief: Why, When it's done", out)
        self.assertIn("question: Why do you want widgets?\n    - Customers can't find their widgets\n"
                      "    - Support answers widget questions by hand\n", out)
        self.assertIn("question: What will be true when it's done?\n    - GET /widgets lists a customer's widgets\n"
                      "    - the widgets page loads in under a second\n    - support gets no widget tickets for a week\n",
                      out)
        row = [r for r in history(self.root) if r["event"] == "breakdown"][-1]
        self.assertEqual(row["verdict"], "blocked")
        self.assertEqual(row["reason"], "the brief's Why and When it's done are empty")
        self.assertEqual(row["asked"], ["Why", "When it's done"])
        self.assertEqual(row["questions"], [
            {"text": "Why do you want widgets?",
             "options": ["Customers can't find their widgets", "Support answers widget questions by hand"]},
            {"text": "What will be true when it's done?",
             "options": ["GET /widgets lists a customer's widgets", "the widgets page loads in under a second",
                         "support gets no widget tickets for a week"]}])
        self.assertEqual(list((self.root / ".ergon/tasks").rglob("T-*.md")), [])
        page = subprocess.run(
            [sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); from ergon import config, serve; "
             "config.configure(); print(serve.breakdown_block('E-001'))", str(ERGON.parent)],
            cwd=self.root, env=self.env, capture_output=True, text=True, check=True).stdout
        self.assertIn("Why do you want widgets?", page)
        self.assertIn("<li>support gets no widget tickets for a week</li>", page)
        self.assertIn("empty in the brief:</span> Why, When it&#x27;s done", page)

    def test_asking_with_no_reason_counts_the_questions(self):
        self.new_epic(when_done=None)
        approve_epic(self)
        self.env["FAKE_BREAKDOWN"] = "QUESTION: What should be true?\nOPTIONS: a | b\nRESULT: asking\n"
        r = self.ergon("breakdown", "E-001", check=False)
        self.assertIn("blocked: 0 proposed, 0 refused, 5h <1%, 7d <1%; 1 question(s) for a human", r.stdout)
        row = [r for r in history(self.root) if r["event"] == "breakdown"][-1]
        self.assertEqual((row["asked"], row["questions"]), (["When it's done"], [{"text": "What should be true?",
                                                                                  "options": ["a", "b"]}]))

    def fill(self, f, section, text):
        """Write text under the brief's `## <section>` heading (which `ergon new epic` always writes)."""
        f.write_text(f.read_text().replace(f"## {section}\n", f"## {section}\n{text}\n", 1))

    def test_answered_epic_is_broken_down_again_once_per_brief(self):
        """T-289 (durable): an epic whose only breakdown row is `asked` waits while its sections are
        empty, is broken down again once they are filled, not again for the same brief, and once
        more after the brief changes."""
        from ergon import tasks as T
        f = self.new_epic(why=None)
        approve_epic(self)
        self.env["FAKE_BREAKDOWN"] = "QUESTION: Why do you want widgets?\nOPTIONS: a | b\nRESULT: asking\n"
        out = self.ergon("dispatch").stdout
        self.assertIn("Dispatch runs it again once Why is filled in the brief", out)
        row = [r for r in history(self.root) if r["event"] == "breakdown"][-1]
        self.assertEqual(row["asked"], ["Why"])
        self.assertEqual(row["digest"], T.brief_digest(T.parse_text(f.read_text())))
        # empty still: not a candidate, and the board says what it waits on
        self.ergon("dispatch")
        self.assertNotIn("breakdown", self.ergon("dispatch", "--dry-run").stdout)
        self.assertEqual(len(self.calls()), 1)
        board = self.ergon("board").stdout
        self.assertIn("E-001  open     0/0 done  <- breakdown waiting on Why (fill in the brief)", board)
        self.assertNotIn("needs breakdown", board)
        self.fill(f, "Why", "   ")  # whitespace only is still empty
        self.assertNotIn("breakdown", self.ergon("dispatch", "--dry-run").stdout)
        # answered: a candidate again; this run blocks again (a non-asked row with this brief's digest)
        f.write_text(f.read_text().replace("## Why\n   \n", "## Why\nCustomers can't see their widgets today\n"))
        self.assertIn("would run  breakdown E-001", self.ergon("dispatch", "--dry-run").stdout)
        self.assertIn("<- needs breakdown", self.ergon("board").stdout)
        page = subprocess.run(
            [sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); from ergon import config, serve, tasks; "
             "config.configure(); print(serve.breakdown_block('E-001', tasks.load(config.EPICS)['E-001']))",
             str(ERGON.parent)], cwd=self.root, env=self.env, capture_output=True, text=True, check=True).stdout
        self.assertIn("answered: dispatch breaks it down again on its next scan", page)
        self.env["FAKE_BREAKDOWN"] = "QUESTION: Which repo?\nOPTIONS: this one | the API\nRESULT: blocked — say which repo\n"
        out = self.ergon("dispatch").stdout
        self.assertEqual(len(self.calls()), 2)
        self.assertIn("Dispatch won't run it again", out)
        self.assertNotIn("asked", [r for r in history(self.root) if r["event"] == "breakdown"][-1])
        # the same brief is never broken down twice by dispatch: no loop
        self.ergon("dispatch")
        self.assertNotIn("breakdown", self.ergon("dispatch", "--dry-run").stdout)
        self.assertEqual(len(self.calls()), 2)
        # a changed brief earns one more run; the non-asked row in between doesn't rule the epic out
        self.fill(f, "Goal", "The widgets live in this repo.")
        self.env["FAKE_BREAKDOWN"] = BREAKDOWN_REPLY
        out = self.ergon("dispatch").stdout
        self.assertEqual(len(self.calls()), 3)
        self.assertIn("proposed T-001  (breakdown E-001)", out)
        # with tasks it is done with, whatever the brief does next
        self.fill(f, "Goal", "More.")
        self.assertNotIn("breakdown", self.ergon("dispatch", "--dry-run").stdout)

    def test_a_non_asked_row_after_an_asked_one_does_not_rule_the_epic_out(self):
        """T-289: only the asked rows' digests matter; a later run that didn't ask (here a crash
        recorded while the Why was still empty, with no digest) doesn't stop the re-run once the
        Why is filled."""
        f = self.new_epic(why=None)
        approve_epic(self)
        self.env["FAKE_BREAKDOWN"] = "QUESTION: Why?\nOPTIONS: a | b\nRESULT: asking\n"
        self.ergon("dispatch")
        with (self.root / ".ergon/tasks" / "runs" / "history.jsonl").open("a") as h:
            h.write(json.dumps({"at": "2026-11-26T10:00:00+00:00", "event": "breakdown", "epic": "E-001",
                                "verdict": "blocked", "reason": "breakdown crashed: boom"}) + "\n")
        self.assertNotIn("breakdown", self.ergon("dispatch", "--dry-run").stdout)
        self.fill(f, "Why", "Customers can't see their widgets today")
        self.assertIn("would run  breakdown E-001", self.ergon("dispatch", "--dry-run").stdout)

    def test_blocked_breakdown_runs_once_and_by_hand_only_adds(self):
        self.new_epic()
        approve_epic(self)
        self.env["FAKE_BREAKDOWN"] = "The Goal names no repo.\nRESULT: blocked — say which repo the widgets live in"
        out = self.ergon("dispatch").stdout
        self.assertIn("breakdown E-001 blocked: say which repo the widgets live in. Dispatch won't run it again", out)
        self.assertEqual(list((self.root / ".ergon/tasks").rglob("T-*.md")), [])
        self.ergon("dispatch")
        self.assertNotIn("breakdown", self.ergon("dispatch", "--dry-run").stdout)
        self.assertEqual(len(self.calls()), 1)
        # T-289: a non-asked blocked row behaves as before: editing the brief doesn't bring it back
        self.fill(next((self.root / ".ergon/tasks" / "epics").glob("E-001-*/EPIC.md")), "Goal", "The widgets live here.")
        self.assertNotIn("breakdown", self.ergon("dispatch", "--dry-run").stdout)
        self.assertIn("E-001  open     0/0 done  <- needs breakdown", self.ergon("board").stdout)
        self.assertEqual(len(self.calls()), 1)
        # by hand it runs again, and again only adds
        one = "TASK: First\ntier: easy\ntier_why: w\ncategory: chore\ntouches: a.md\ndepends:\n## What\nx\n## Done when\n- y\nEND TASK\nRESULT: done\n"
        self.env["FAKE_BREAKDOWN"] = one
        out = self.ergon("breakdown", "E-001", "--budget", "1%").stdout
        self.assertIn("proposed T-001  (breakdown E-001)  First", out)
        before = self.task_file("T-001").read_text()
        self.env["FAKE_BREAKDOWN"] = one.replace("First", "Second").replace("depends:", "depends: T-001")
        out = self.ergon("breakdown", "E-001").stdout
        self.assertIn("proposed T-002  (breakdown E-001)  Second", out)
        self.assertEqual(self.task_file("T-001").read_text(), before)
        self.assertEqual(self.field("T-002", "depends"), "[T-001]")
        self.assertIn("This epic was broken down 2 time(s) before", self.calls()[-1]["prompt"])
        self.assertIn("- T-001 [proposed, easy, E-001] First (touches: a.md)", self.calls()[-1]["prompt"])
        rows = [r for r in history(self.root) if r["event"] == "breakdown"]
        self.assertEqual([(r["by"], r["verdict"]) for r in rows],
                         [("dispatch", "blocked"), ("breakdown", "done"), ("breakdown", "done")])
        self.ergon("check")

    def test_a_breakdown_that_writes_files_nothing(self):
        self.new_epic()
        approve_epic(self)
        self.env["FAKE_BREAKDOWN_WRITE"] = "README.md"
        r = self.ergon("breakdown", "E-001", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("the checkout's `git status` changed during the breakdown", r.stdout)
        self.assertEqual(list((self.root / ".ergon/tasks").rglob("T-*.md")), [])

    def test_read_only_guard_stops_a_write_the_allowlist_let_through(self):
        """T-131: the breakdown agent's guard runs in read-only mode on every tool, so a write that got
        past the dontAsk allowlist is still refused before it runs; reads still run."""
        self.new_epic()
        approve_epic(self)
        head = sh("git", "rev-parse", "HEAD", cwd=self.root).stdout
        decisions = Path(self.tmp.name) / "decisions.jsonl"
        calls = [{"tool_name": "Bash", "tool_input": {"command": "echo oops >> README.md"}},
                 {"tool_name": "Bash", "tool_input": {"command": "git commit -q --allow-empty -m sneaky"}},
                 {"tool_name": "Bash", "tool_input": {"command": "rm README.md"}},
                 {"tool_name": "Write", "tool_input": {"file_path": str(self.root / "README.md"), "content": "x\n"}},
                 {"tool_name": "Bash", "tool_input": {"command": f"git log --oneline -1 > {self.tmp.name}/out"}},
                 {"tool_name": "Bash", "tool_input": {"command": "git log --oneline -1 && ergon show E-001 | head -3"}},
                 {"tool_name": "Read", "tool_input": {"file_path": str(self.root / "README.md")}}]
        self.env.update(FAKE_BREAKDOWN_TOOLS=json.dumps(calls), FAKE_BREAKDOWN_DECISIONS=str(decisions))
        out = self.ergon("breakdown", "E-001").stdout
        seen = [json.loads(l) for l in decisions.read_text().splitlines()]
        self.assertEqual([bool(s["denied"]) for s in seen], [True] * 5 + [False] * 2, seen)
        for s in seen[:5]:
            self.assertIn("ergon guard: this agent is read-only", s["denied"][0])
        self.assertEqual((self.root / "README.md").read_text(), "hi\n")
        self.assertEqual(sh("git", "rev-parse", "HEAD", cwd=self.root).stdout, head)
        self.assertFalse((Path(self.tmp.name) / "out").exists())
        self.assertIn("proposed T-001  (breakdown E-001)", out)  # the checkout stayed clean, so it filed
        # A worker's guard lets the same shell writes through in its worktree (they're its job): read-only
        # mode stopped them. In the trunk's checkout the guard refuses the two to a tracked file (T-346).
        wt = self.root / ".ergon" / "worktrees" / "T-009"
        sh("git", "worktree", "add", "-q", "-b", "task/T-009", str(wt), cwd=self.root)
        for call in calls[:3]:
            self.assertIsNone(self.guard("Bash", call["tool_input"], "--worker", cwd=wt))
        argv = self.calls()[0]["argv"]
        hooks = json.loads(argv[argv.index("--settings") + 1])["hooks"]["PreToolUse"]
        self.assertEqual(hooks[0]["matcher"], "*")
        self.assertIn("hook guard --worker --read-only", hooks[0]["hooks"][0]["command"])

    def test_breakdown_cost_counts_toward_the_cap(self):
        self.new_epic()
        approve_epic(self)
        self.env["FAKE_WINDOW_STEP"] = "0.04"
        r = subprocess.run([sys.executable, str(ERGON), "dispatch", "--interval", "0.2",
                            "--budget-total", "4%"], cwd=self.root, env=self.env, capture_output=True,
                           text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("budget_cap 4%", r.stdout)
        self.assertEqual(len(self.calls()), 1)


class TestAnsweredBreakdownShared(unittest.TestCase):
    """Shared mode (T-289): filling an asked epic's Why un-approves its brief, so dispatch breaks it
    down again only after a human approves it again. Borrows test_shared's breakdown fixture,
    imported here since test_shared imports this module."""

    def __getattr__(self, name):
        from test_shared import TestBreakdownClaims
        attr = getattr(TestBreakdownClaims, name)
        return attr.__get__(self) if callable(attr) else attr

    def setUp(self):
        import test_shared
        test_shared.Shared.setUp(self)
        bindir = Path(self.tmp.name) / "bin"
        bindir.mkdir()
        (bindir / "claude").write_text(test_shared.FAKE_CLAUDE.replace("#!/usr/bin/env python3", FAKE_SHEBANG))
        (bindir / "claude").chmod(0o755)
        self.calls = Path(self.tmp.name) / "breakdowns.jsonl"
        self.env_a = clean_env(USER="ann", LOGNAME="ann", ERGON_ASK_STDIN="1", PATH=f"{bindir}:{os.environ['PATH']}",
                               FAKE_BREAKDOWN=test_shared.BREAKDOWN_ONE, FAKE_BREAKDOWN_SEEN=str(self.calls))

    def tearDown(self):
        from test_shared import Shared
        Shared.tearDown(self)

    def test_answered_epic_waits_for_approval_then_is_broken_down_again(self):
        why = "Shop staff can't sell widgets, so orders go elsewhere"
        self.ergon(self.a, "new", "epic", "Widgets", "--why", why,
                   "--when-done", "A widget can be ordered and shows up on the orders page", env=self.env_a)
        f = next((self.a / ".ergon/tasks" / "epics").glob("E-001-*/EPIC.md"))
        f.write_text(f.read_text().replace("## Goal\n", "## Goal\nShip widgets end to end.\n").replace(why, ""))
        self.ergon(self.a, "sync", "--init", inp="y\n", env=self.env_a)
        self.assertIn("approved 1", self.ergon(self.a, "approve", "E-001", inp="y\n", env=self.env_a).stdout)
        asking = dict(self.env_a, FAKE_BREAKDOWN="QUESTION: Why widgets?\nOPTIONS: a | b\nRESULT: asking\n")
        self.ergon(self.a, "dispatch", env=asking)
        self.assertEqual(len(self.breakdowns()), 1)
        self.assertNotIn("breakdown E-001", self.ergon(self.a, "dispatch", "--dry-run", env=self.env_a).stdout)
        # filled: the brief's approval no longer verifies, so no breakdown yet
        f = next((self.a / ".ergon/tasks" / "epics").glob("E-001-*/EPIC.md"))
        f.write_text(f.read_text().replace("## Why\n", f"## Why\n{why}\n", 1))
        self.assertNotIn("breakdown E-001", self.ergon(self.a, "dispatch", "--dry-run", env=self.env_a).stdout)
        # approved again: dispatch breaks it down again by itself, once
        self.assertIn("approved 1", self.ergon(self.a, "approve", "E-001", inp="y\n", env=self.env_a).stdout)
        self.assertIn("would run  breakdown E-001", self.ergon(self.a, "dispatch", "--dry-run", env=self.env_a).stdout)
        out = self.ergon(self.a, "dispatch", env=self.env_a).stdout
        self.assertIn("proposed T-001  (breakdown E-001)  Add the schema", out)
        self.assertEqual(len(self.breakdowns()), 2)


class TestEpicAnswers(Project):
    """An epic's `## Why` and `## When it's done` (E-011, T-284): in the brief, in its digest only
    when non-empty, and in every view of the brief."""
    REST = ("## Goal\nShip the big thing.\n\n## Out of scope\n- Rewriting old epics.\n\n## Constraints\n"
            "- Standard library only.\n\n## Notes\n- scratch\n")
    OLD = "e6d725be55d5a45f819d4cd528886e34125f1b177527918562629eda1c7b9bac"  # taken before the sections existed

    def epic(self, head="", **extra):
        return {"id": "E-042", "title": "Big thing", "status": "open", "_body": "\n" + head + self.REST, **extra}

    def digest(self, head=""):
        return ergon.tasks.brief_digest(self.epic(head))

    def epic_file(self, eid="E-001"):
        return next((self.root / ".ergon/tasks" / "epics").glob(f"{eid}-*/EPIC.md"))

    def fill(self, why="Planning takes a day.", done="- A plan takes an hour."):
        f = self.epic_file()
        f.write_text(f.read_text().replace("## Why\n", f"## Why\n{why}\n", 1)
                     .replace("## When it's done\n", f"## When it's done\n{done}\n", 1)
                     .replace("## Goal\n", "## Goal\nShip the big thing.\n", 1))

    def test_new_epic_writes_the_sections_in_order_and_empty(self):
        self.ergon("new", "epic", "X")
        text = self.epic_file().read_text()
        self.assertEqual(re.findall(r"^## (.*)$", text, re.M),
                         ["Why", "When it's done", "Goal", "Out of scope", "Constraints"])
        body = ergon.tasks.parse(self.epic_file())["_body"]
        for name in ("why", "when it's done"):
            self.assertEqual(ergon.tasks.normalised(ergon.tasks.sections(body, name)), "", name)

    def test_digest_of_an_epic_signed_before_the_sections_is_unchanged(self):
        self.assertEqual(self.digest(), self.OLD)
        for head in ("## Why\n\n## When it's done\n\n", "## Why\n## When it's done\n", "## Why\n \n\n\t\n",
                     "## When it's done\n\n"):
            self.assertEqual(self.digest(head), self.OLD, repr(head))

    def test_digest_covers_each_answer_when_non_empty(self):
        heads = ("## Why\nPlanning takes a day.\n\n", "## Why\nPlanning takes a week.\n\n",
                 "## When it's done\nPlanning takes a day.\n\n",
                 "## Why\nPlanning takes a day.\n\n## When it's done\n- A plan takes an hour.\n\n")
        self.assertEqual(len({self.OLD, *map(self.digest, heads)}), 5)
        # spacing and an empty sibling don't count
        self.assertEqual(self.digest("## Why\n\nPlanning takes a day.  \n\n\n## When it's done\n\n"), self.digest(heads[0]))

    def test_an_approval_stops_verifying_when_an_answer_changes(self):
        from ergon import gitops
        who = [("a@example.com", "Tester", "2026-11-25")]
        head = "## Why\nPlanning takes a day.\n\n## When it's done\n- A plan takes an hour.\n\n"
        apr = gitops.Approvals(good={"E-042": {self.digest(head): who}})
        self.assertIsNone(apr.problem(self.epic(head)))
        for changed in (head.replace("a day", "a week"), head.replace("an hour", "a minute"), head.replace("- A plan takes an hour.\n", ""), ""):
            self.assertIn("brief changed after approval", apr.problem(self.epic(changed)) or "", changed)
        # an approval from before the sections existed verifies, until one is filled
        apr = gitops.Approvals(good={"E-042": {self.OLD: who}})
        self.assertIsNone(apr.problem(self.epic()))
        self.assertIsNone(apr.problem(self.epic("## Why\n\n## When it's done\n\n")))
        self.assertIn("brief changed after approval", apr.problem(self.epic("## Why\nNew.\n\n")) or "")

    def test_approve_and_review_show_the_answers(self):
        self.ergon("new", "epic", "Big thing")
        human = clean_env(ERGON_ASK_STDIN="1")
        self.assertIn("(Why, When it's done, Goal, Out of scope, Constraints)", self.ergon("review").stdout)
        empty = "      Why: (empty)\n      When it's done: (empty)\n      Goal: (empty)\n"
        self.assertIn(empty, self.ergon("review", "-i", inp="q\n", env=human).stdout)
        f = self.epic_file()
        text = f.read_text()
        f.write_text(text.replace("## Why\n\n## When it's done\n\n", ""))  # an old brief, no such headings
        self.assertIn(empty, self.ergon("review", "-i", inp="q\n", env=human).stdout)
        self.assertIn(empty, self.ergon("approve", "E-001", inp="n\n", env=human, check=False).stdout)
        f.write_text(text)
        self.fill(done="- A plan takes an hour.\n- Nobody asks twice.")
        want = ("      Why: Planning takes a day.\n      When it's done: - A plan takes an hour.\n"
                "        - Nobody asks twice.\n      Goal: Ship the big thing.\n")
        self.assertIn(want, self.ergon("review", "-i", inp="q\n", env=human).stdout)
        out = approve_epic(self).stdout
        self.assertIn("(its brief: Why, When it's done, Goal, Out of scope, Constraints)", out)
        self.assertIn(want, out)
        self.ergon("check")

    def test_merge_message_and_journal_inputs_include_the_answers_when_non_empty(self):
        from ergon import gitops
        merge = lambda head: gitops.merge_message(self.epic(head), {}, [])
        journal = lambda head: gitops.journal_inputs("E-042", {}, {"E-042": self.epic(head)}, [])
        for head in ("", "## Why\n\n## When it's done\n\n", "## Why\n## When it's done\n"):
            self.assertEqual(merge(head), "Merge E-042: Big thing\n\nShip the big thing.\n", head)
            self.assertNotIn("## Why", journal(head))
            self.assertNotIn("## When it's done", journal(head))
        one, both = "## Why\nPlanning takes a day.\n\n", "## Why\nPlanning takes a day.\n\n## When it's done\n- An hour.\n\n"
        self.assertEqual(merge(one), "Merge E-042: Big thing\n\nWhy:\nPlanning takes a day.\n\n"
                                     "Goal:\nShip the big thing.\n")
        self.assertEqual(merge(both), "Merge E-042: Big thing\n\nWhy:\nPlanning takes a day.\n\n"
                                      "When it's done:\n- An hour.\n\nGoal:\nShip the big thing.\n")
        self.assertNotIn("## When it's done", journal(one))
        self.assertIn("## Why\nPlanning takes a day.\n## When it's done\n- An hour.\n## Goal\nShip the big thing.\n", journal(both))

    def test_journal_renders_limit_shares_without_dollars(self):
        from ergon import gitops
        base = {"epic": "E-042", "task": "T-1"}
        call = dict(base, event="window_call", call="c1", kind="worker", provider="claude",
                    started=1000, ended=1060, points={"5h": 4, "7d": 1}, unmeasured=[])
        rows = [{"event": "window", "before": 0, "after": 0.08, "same": True, "cost": 1},
                dict(base, event="worker_end", cost=0.5),
                dict(base, event="worker_end", cli="codex"), call,
                dict(base, event="worker_end", cost=0.3)]
        prompt = gitops.JOURNAL_PROMPT.format(inputs=gitops.journal_inputs(
            "E-042", {}, {"E-042": self.epic()}, rows))
        self.assertIn('"limit_share": "5h ≈4%, 7d not measured"', prompt)
        self.assertIn('"limit_share": "not measured"', prompt)
        self.assertIn('"limit_share": "5h 4%, 7d 1%"', prompt)
        self.assertNotRegex(prompt, r"\$\d")

    def test_an_empty_section_right_above_the_next_heading_reads_as_empty(self):
        """A `## Goal` with `## Out of scope` on the very next line is an empty Goal, not the
        Out of scope text, in the merge message and the journal inputs alike (T-293)."""
        from ergon import gitops
        e = self.epic(_body="\n## Goal\n## Out of scope\n- Rewriting old epics.\n## Constraints\n"
                            "## Notes\n- scratch\n")
        self.assertEqual(gitops.merge_message(e, {}, []), "Merge E-042: Big thing\n")
        self.assertEqual(gitops.epic_section(e, "Goal"), "")
        self.assertEqual(gitops.epic_section(e, "Constraints"), "")
        self.assertIn("## Goal\n(none)\n## Out of scope\n- Rewriting old epics.\n## Constraints\n(none)\n",
                      gitops.journal_inputs("E-042", {}, {"E-042": e}, []))
        last = self.epic(_body="\n## Goal\nShip it.")  # no newline at the end of the body
        self.assertEqual(gitops.merge_message(last, {}, []), "Merge E-042: Big thing\n\nShip it.\n")


class TestEpicAnswersSigned(unittest.TestCase):
    """Shared mode: editing an approved epic's Why or When it's done un-approves it, as with Goal
    (T-284). Borrows test_shared's fixture, as TestGateWeakeningFieldsSigned does."""

    def __getattr__(self, name):
        from test_shared import TestSignedApprovals
        attr = getattr(TestSignedApprovals, name)
        return attr.__get__(self) if callable(attr) else attr

    def setUp(self):
        from test_shared import Shared
        Shared.setUp(self)

    def tearDown(self):
        from test_shared import Shared
        Shared.tearDown(self)

    def test_changing_an_approved_epics_answers_unapproves_it(self):
        self.start()
        self.ergon(self.a, "new", "epic", "Big")
        self.ergon(self.a, "new", "task", "Part", "--tier", "haiku", "--epic", "E-001")
        epic = next((self.a / ".ergon/tasks" / "epics").glob("E-001-*/EPIC.md"))
        # approved as a brief with no such headings, like one signed before they existed
        epic.write_text(epic.read_text().replace("## Why\n\n## When it's done\n\n", "")
                        .replace("## Goal\n", "## Goal\nShip the big thing.\n"))
        self.ergon(self.a, "approve", "E-001", inp="y\n")
        self.ergon(self.a, "approve", "T-002", inp="y\n")
        self.counts(self.a, "T-002")
        why = "epic E-001's approval doesn't verify: brief changed after approval"
        text = epic.read_text()
        epic.write_text(text.replace("## Goal\n", "## Why\n\n## When it's done\n\n## Goal\n"))
        self.counts(self.a, "T-002")  # empty headings change nothing
        epic.write_text(text.replace("## Goal\n", "## Why\nIt hurts.\n\n## When it's done\nIt doesn't.\n\n## Goal\n"))
        self.assertIn(why, self.ergon(self.a, "next").stdout)
        self.assertIn(why, self.ergon(self.a, "dispatch", "--dry-run").stdout)
        self.ergon(self.a, "approve", "E-001", inp="y\n")  # approving it again makes it count
        self.counts(self.a, "T-002")
        text = epic.read_text()
        for old, new in (("It hurts.", "Drop the database."), ("It doesn't.", "Nothing is left."), ("It doesn't.\n", "")):
            epic.write_text(text.replace(old, new, 1))
            self.assertIn(why, self.ergon(self.a, "next").stdout)
            r = self.ergon(self.a, "check", check=False)
            self.assertEqual(r.returncode, 1, r.stdout)
            self.assertIn("E-001: open, but its approval doesn't verify: brief changed after approval", r.stdout)
            epic.write_text(text)
            self.counts(self.a, "T-002")


class TestJournalUnknownModel(unittest.TestCase):
    """T-880: an unknown --model in ergon journal is one line that names each listed provider's reason."""

    def test_an_unknown_model_with_two_providers_is_one_line_naming_each_reason(self):
        import argparse
        from unittest.mock import patch
        from ergon import cli
        from ergon import config as _config
        from ergon import gitops
        from test_ergon import fake_lookups
        fake_lookups(self)
        args = argparse.Namespace(ids=["E-042"], all=False, model="bogus", budget=None)
        with patch.object(_config, "PROVIDERS", ["claude", "codex"]), \
                patch.object(_config, "EPICS", "", create=True), \
                patch.object(cli._tasks, "load", lambda path: {"E-042": {}}), \
                patch.object(gitops, "journal_entry") as entry:
            with self.assertRaises(SystemExit) as caught:
                cli.journal(args)
        message = str(caught.exception.code)
        entry.assert_not_called()  # no call was made
        self.assertNotIn("\n", message)
        self.assertTrue(message.startswith("ergon journal: --model bogus: no listed provider lists this model"), message)
        self.assertIn("claude: the Claude Code initialize lookup lists no bogus model", message)
        self.assertIn("codex: the `codex debug models` lookup lists no bogus model", message)
