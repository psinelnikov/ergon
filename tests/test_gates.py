"""Tests for `ergon gates` (split from test_ergon.py, T-436); shared fixtures live in test_ergon.py.

Run: python3 tests/run_parallel.py (in parallel), or python3 -m unittest discover -s tests
"""
import contextlib
import fcntl
import io
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import textwrap
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_ergon import (DispatchProject, ERGON, FAKE_SHEBANG, Project, approve_epic, clean_env, events,  # noqa: E402
                        fake_claude, git_init, history, sh, stamp)
import test_dispatch  # noqa: E402  (a module: its tests stay test_dispatch's)
import test_review  # noqa: E402


class KilledGate:
    """T-901: a gate that a second Ctrl-C kills gives no verdict. A gate command hangs with `self.hang`,
    which says on disk that it runs; `interrupted` then sends the signals to ergon, and to it alone."""

    @property
    def ready(self):
        return Path(self.tmp.name) / "gate-runs"

    @property
    def hang(self):
        return f"{{ touch {shlex.quote(str(self.ready))}; sleep 60; }}"

    def interrupted(self, *args, times=2, feed=None):
        """Run `ergon *args`, send it `times` SIGINTs once the gate hangs, and return its output.
        `feed` is a scripted answer to a prompt (ERGON_ASK_STDIN)."""
        # SIGINT back to its default: a suite started in the background has it ignored (T-718)
        env = dict(self.env, ERGON_ASK_STDIN="1") if feed else self.env
        p = subprocess.Popen([sys.executable, str(ERGON), *args], cwd=self.root, env=env, text=True,
                             stdin=subprocess.PIPE if feed else subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
        if feed:
            p.stdin.write(feed)
            p.stdin.flush()
        deadline = time.monotonic() + 60
        while not self.ready.exists() and p.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        for _ in range(times):
            time.sleep(0.5)  # two signals at once count as one
            p.send_signal(signal.SIGINT)
        out = p.communicate(timeout=30)[0]
        self.assertTrue(self.ready.exists(), f"the gate never hung: {out}")
        return out

    def assert_no_verdict(self, out, *verified):
        """T-001 blocks as a killed worker's task does; its only `verify` rows are `verified`, each `ok`."""
        rows = [r for r in history(self.root) if r["task"] == "T-001"]
        self.assertEqual(self.status("T-001"), "blocked", out)
        self.assertEqual([r["ok"] for r in rows if r["event"] == "verify"], list(verified), out)
        self.assertFalse([r for r in rows if r["event"] in ("prove", "harden", "incident")], out)
        self.assertFalse(list((self.root / ".ergon/tasks" / "runs").glob("incidents/*T-001*")))
        (block,) = [r for r in rows if r["event"] == "blocked"]
        self.assertTrue(block["reason"].startswith("killed by a second Ctrl-C"), block)
        self.assertEqual((block["asked"], block.get("gate")), (False, None))
        self.assertEqual([p.name[:5] for p in (self.root / ".ergon/tasks" / "items").rglob("T-*.md")], ["T-001"], out)
        self.assertNotIn("(T-001)", sh("git", "log", "--format=%s", "main", cwd=self.root).stdout)


class TestAcceptInterrupted(KilledGate, DispatchProject):
    """T-905: a Ctrl-C in the gates of the accept command on a merge with a moved base puts the branch back."""

    def test_ctrl_c_in_the_gates_of_the_merge_leaves_no_ungated_merge(self):
        # the gates hang once other.txt is in the merge; before the merge they pass
        hang = f"test ! -e other.txt || {self.hang}"
        test_dispatch.TestAccept.held_task_with_cleanly_moved_base(self, verify=hang)
        tip = sh("git", "rev-parse", "task/T-001", cwd=self.root).stdout
        main = sh("git", "rev-parse", "main", cwd=self.root).stdout
        out = self.interrupted("accept", "T-001", times=1, feed="y\n")
        self.assertIn("merging  T-001", out)
        self.assertEqual(sh("git", "rev-parse", "task/T-001", cwd=self.root).stdout, tip, out)  # merge undone
        self.assertEqual(self.status("T-001"), "review", out)
        self.assertEqual(sh("git", "rev-parse", "main", cwd=self.root).stdout, main)
        self.ready.unlink()
        env = dict(self.env, ERGON_ASK_STDIN="1")
        again = subprocess.Popen([sys.executable, str(ERGON), "accept", "T-001"], cwd=self.root, env=env, text=True,
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            again.stdin.write("y\n")
            again.stdin.flush()
            deadline = time.monotonic() + 30
            while not self.ready.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(self.ready.exists())  # the next accept runs the gates on the merge again
        finally:
            again.kill()
            again.communicate()


class TestKilledEpicGate(KilledGate, DispatchProject):
    """The gates on an epic's merge with a moved trunk: a kill stops the merge and puts the branch back."""

    def setUp(self):
        super().setUp()
        (self.root / "shared.txt").write_text("base\n")
        cfg = self.root / ".ergon/config.toml"
        cfg.write_text(f"verify = {json.dumps(self.hang)}\n" + cfg.read_text())
        self.commit(self.root, "shared file")
        self.ergon("new", "epic", "Big thing")
        epic = self.epic_file()
        epic.write_text(epic.read_text().replace("## Goal\n", "## Goal\nShip the big thing.\n"))
        approve_epic(self)
        self.ergon("new", "task", "Part one", "--tier", "sonnet", "--epic", "E-001")
        stamp(self.task_file("T-001"))
        self.ergon("start", "E-001")
        self.ewt = self.root / ".ergon" / "worktrees" / "E-001"

    def commit(self, tree, msg):
        sh("git", "add", "-A", cwd=tree)
        sh("git", "commit", "-qm", msg, cwd=tree)

    def epic_file(self):
        return next((self.root / ".ergon/tasks" / "epics").glob("E-001-*/EPIC.md"))

    def assert_put_back(self, *command, conflict=False, times=2):
        (self.root / ("shared.txt" if conflict else "trunk.txt")).write_text("trunk\n")
        self.commit(self.root, "Trunk change")
        self.ergon("set", "T-001", "status=doing", cwd=self.ewt)
        (self.ewt / ("shared.txt" if conflict else "epic.txt")).write_text("epic\n")
        self.commit(self.ewt, "Part one (T-001)")
        self.ergon("set", "T-001", "status=done", cwd=self.ewt)
        tips = lambda: sh("git", "rev-parse", "main", "HEAD", cwd=self.ewt).stdout
        before = tips()
        out = self.interrupted(*command, times=times)
        self.assertEqual(tips(), before, out)
        self.assertIn("status: open", self.epic_file().read_text())
        self.assertFalse([r for r in history(self.root) if r["event"] in ("verify", "incident")], out)
        return out

    def test_a_kill_during_the_gates_on_a_clean_merge(self):
        self.assertIn("not merged: killed by a second Ctrl-C", self.assert_put_back("dispatch"))

    def test_a_kill_during_the_gates_on_the_resolvers_merge(self):
        cfg = self.root / ".ergon/config.toml"
        cfg.write_text("conflict_rounds = 1\n" + cfg.read_text())
        self.assertIn("not merged: killed by a second Ctrl-C", self.assert_put_back("dispatch", conflict=True))

    def test_a_ctrl_c_during_finish(self):
        # The next finish would else take the merge left on the branch as one the gates passed.
        out = self.assert_put_back("finish", "E-001", times=1)
        self.assertIn("E-001 not merged: interrupted.", out)


class TestGateLayers(KilledGate, DispatchProject):
    """[gates] static then runtime: first red stops the rest; rounds count per task."""
    config = DispatchProject.config.replace('worker_rules = ".ergon/WORKER.md"', 'worker_rules = ".ergon/WORKER.md"\n'
                                            '        verify_rounds = 2')

    def setUp(self):
        super().setUp()
        self.seen = Path(self.tmp.name) / "seen.jsonl"
        home = Path(self.tmp.name) / "home"
        home.mkdir()
        self.env.update(FAKE_SEEN=str(self.seen), HOME=str(home), FAKE_TRANSCRIPT_AGE="0",
                        FAKE_FIX_RESULT="tried\nRESULT: done")
        self.env.pop("CLAUDE_CONFIG_DIR", None)
        self.ergon("new", "task", "Layered", "--tier", "haiku")
        stamp(self.task_file("T-001"))

    def gates(self, body):
        cfg = self.root / ".ergon/config.toml"
        cfg.write_text(cfg.read_text() + "\n[gates]\n" + body)

    def rows(self):
        return [r for r in history(self.root) if r["task"] == "T-001" and r["event"] == "verify"]

    def test_red_static_never_runs_runtime(self):
        self.gates('static = "echo lint-bad; exit 1"\nruntime = "touch runtime-ran"\n')
        out = self.ergon("dispatch").stdout
        self.assertEqual(self.status("T-001"), "blocked", out)
        self.assertFalse(list(self.root.glob("**/runtime-ran")))
        rows = self.rows()
        self.assertEqual([(r["layer"], r["ok"]) for r in rows], [("static", False)] * 3)  # 1 + 2 rounds, per task
        calls = [json.loads(l) for l in self.seen.read_text().splitlines()]
        self.assertIn("static", calls[1]["prompt"])
        self.assertIn("static gate", calls[1]["prompt"])

    def test_static_green_then_runtime(self):
        self.gates('static = "true"\nruntime = "true"\n')
        self.assertEqual(self.status("T-001"), "ready")
        self.ergon("dispatch")
        self.assertEqual(self.status("T-001"), "done")
        self.assertEqual([(r["layer"], r["ok"]) for r in self.rows()], [("static", True), ("runtime", True)])

    def test_verify_alone_is_runtime(self):
        cfg = self.root / ".ergon/config.toml"
        cfg.write_text('verify = "true"\n' + cfg.read_text())
        self.ergon("dispatch")
        self.assertEqual([(r["layer"], r["ok"]) for r in self.rows()], [("runtime", True)])

    def test_a_killed_task_gate_saves_no_incident(self):  # T-901
        self.gates(f"runtime = {json.dumps(self.hang)}\n")
        self.assert_no_verdict(self.interrupted("dispatch"))

    def test_a_killed_gate_on_the_merge_with_a_moved_base(self):  # T-901
        # The first gate run moves main, so dispatch merges it in and runs the gate again.
        moves = f"git -C {shlex.quote(str(self.root))} commit -q --allow-empty -m moved"
        self.gates("runtime = " + json.dumps(f"if test -e ../ran; then {self.hang}; fi; touch ../ran; {moves}") + "\n")
        self.assert_no_verdict(self.interrupted("dispatch"), True)

    def test_dry_run_prints_gates(self):
        self.gates('static = "lint-cmd"\nruntime = "test-cmd"\n')
        out = self.ergon("dispatch", "--dry-run").stdout
        self.assertIn("static gate `lint-cmd`", out)
        self.assertIn("runtime gate `test-cmd`", out)

    def test_jobs_takes_a_slot_outside_the_state_lock(self):  # T-902
        # The gate takes the state lock itself: it can only if dispatch doesn't hold it around the gate.
        lock = self.root / ".ergon/tasks" / "items" / ".lock"
        probe = f"import fcntl; fcntl.flock(open({str(lock)!r}, 'a'), fcntl.LOCK_EX | fcntl.LOCK_NB)"
        self.gates(f"jobs = 1\nruntime = {json.dumps(shlex.join([sys.executable, '-c', probe]))}\n")
        out = self.ergon("dispatch").stdout
        self.assertEqual(self.status("T-001"), "done", out)
        self.assertEqual([r["ok"] for r in self.rows()], [True], out)
        self.assertTrue((self.root / ".ergon/tasks" / "runs" / "dispatch" / "gate-slots" / "0.lock").exists())


class TestGateSlots(Project):
    """T-902: [gates] jobs caps the gate commands that run at once, across threads and processes."""
    BUSY = "mkdir {d}/busy || exit 3; sleep {s}; rmdir {d}/busy"  # exit 3: another gate runs right now

    def setUp(self):
        super().setUp()
        from ergon import config, history, runner, weakening, worker
        self.config, self.history, self.runner, self.weakening, self.worker = config, history, runner, weakening, worker
        saved = dict(vars(config))

        def restore():
            for k in set(vars(config)) - set(saved):
                delattr(config, k)
            vars(config).update(saved)
            runner.KILL_ALL.clear()
        self.addCleanup(restore)
        config.configure(self.root)
        self.slots = self.root / ".ergon/tasks" / "runs" / "dispatch" / "gate-slots"

    def jobs(self, n):
        self.config.GATE_JOBS = n

    def busy(self, s=0.6):
        return self.BUSY.format(d=shlex.quote(str(self.root)), s=s)

    def gate(self, tid, cmd, got):
        """Run one task gate in a thread; its result (None: green, else the reason, or Killed) lands in got[tid]."""
        def run():
            try:
                got[tid] = self.weakening._run_gate({"id": tid}, self.root, "runtime", cmd, None)
            except self.runner.Killed as err:
                got[tid] = err
        t = threading.Thread(target=run)
        t.start()
        return t

    def holder(self, release):
        """A thread that holds a slot until `release` is set; returns once it holds it."""
        held = threading.Event()

        def run():
            with self.runner.gate_slot("T-100", "holder"):
                held.set()
                release.wait(30)
        t = threading.Thread(target=run)
        t.start()
        self.addCleanup(t.join, 30)
        self.addCleanup(release.set)
        self.assertTrue(held.wait(10))
        return t

    def rows(self, tid):
        return [r for r in history(self.root) if r["task"] == tid and r["event"] == "verify"]

    def assert_free(self):
        for n in range(self.config.GATE_JOBS):
            with open(self.slots / f"{n}.lock", "a") as f:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)  # raises BlockingIOError if still held

    def test_jobs_1_two_threads_never_overlap(self):
        self.jobs(1)
        got, out = {}, io.StringIO()
        with contextlib.redirect_stdout(out):
            for t in [self.gate(tid, self.busy(), got) for tid in ("T-001", "T-002")]:
                t.join(30)
        self.assertEqual(got, {"T-001": None, "T-002": None})
        self.assertEqual(out.getvalue().count("for a gate slot, all 1 in use"), 1, out.getvalue())
        waited = [r for tid in ("T-001", "T-002") for r in self.rows(tid) if "waited" in r]
        self.assertEqual(len(waited), 1)
        self.assertGreater(waited[0]["waited"], 0.3)
        self.assertLess(waited[0]["seconds"], 1.0)  # its own run only, not the other's too
        self.assert_free()

    def test_jobs_1_two_processes_never_overlap(self):
        cfg = self.root / ".ergon/config.toml"
        cfg.write_text(cfg.read_text() + "\n[gates]\njobs = 1\n")
        script = ("import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1])\n"
                  "from ergon import config, weakening\nconfig.configure(Path(sys.argv[2]))\n"
                  "print(weakening._run_gate({'id': sys.argv[3]}, Path(sys.argv[2]), 'runtime', sys.argv[4], None))\n")
        procs = [subprocess.Popen([sys.executable, "-c", script, str(ERGON.parent), str(self.root), tid, self.busy()],
                                  cwd=self.root, env=self.env, stdout=subprocess.PIPE, text=True)
                 for tid in ("T-001", "T-002")]
        outs = [p.communicate(timeout=60)[0] for p in procs]
        self.assertEqual([o.splitlines()[-1] for o in outs], ["None", "None"], outs)
        self.assertEqual(sum("for a gate slot" in o for o in outs), 1, outs)

    def test_jobs_2_lets_two_overlap_and_a_third_waits(self):
        self.jobs(2)
        first, second = threading.Event(), threading.Event()
        self.holder(first)
        self.holder(second)  # two hold a slot at once
        third, out = threading.Event(), io.StringIO()

        def run():
            with self.runner.gate_slot("T-003", "third"):
                third.set()
        with contextlib.redirect_stdout(out):
            t = threading.Thread(target=run)
            t.start()
            self.assertFalse(third.wait(0.6))
            first.set()
            self.assertTrue(third.wait(10))
            t.join(10)
        self.assertIn("  waiting  T-003  for a gate slot, all 2 in use: third", out.getvalue())

    def test_without_jobs_gates_overlap_and_make_no_lock_file(self):
        got = {}
        for t in [self.gate(tid, self.busy(1), got) for tid in ("T-001", "T-002")]:
            t.join(30)
        self.assertEqual(sorted(v is None for v in got.values()), [False, True], got)  # one saw the other run
        self.assertFalse(self.slots.exists())
        self.assertFalse([r for tid in got for r in self.rows(tid) if "waited" in r])

    def test_a_long_wait_leaves_the_full_time_limit(self):
        self.jobs(1)
        release = threading.Event()
        self.holder(release)
        threading.Timer(1.5, release.set).start()
        got = {}
        with mock.patch.object(self.worker, "VERIFY_TIMEOUT", 1), contextlib.redirect_stdout(io.StringIO()) as out:
            self.gate("T-001", "sleep 0.5", got).join(30)
        self.assertIsNone(got["T-001"])  # waited 1.5 s, past the 1 s limit, and then ran 0.5 s of it
        (row,) = self.rows("T-001")
        self.assertGreaterEqual(row["waited"], 1.0)
        self.assertLess(row["seconds"], 1.0)
        self.assertEqual(out.getvalue().count("waiting  T-001"), 1)  # one line, though it tried many times

    def test_a_slot_is_free_after_a_pass_a_fail_and_a_timeout(self):
        self.jobs(1)
        with mock.patch.object(self.worker, "VERIFY_TIMEOUT", 1):
            for cmd, ok in (("true", True), ("false", False), ("sleep 30", False)):
                why = self.weakening._run_gate({"id": "T-001"}, self.root, "runtime", cmd, None)
                self.assertEqual(why is None, ok, why)
                self.assert_free()
        self.assertEqual([r["exit"] for r in self.rows("T-001")[1:]], [1, None])

    def test_a_slot_is_free_after_its_holder_dies(self):
        cfg = self.root / ".ergon/config.toml"
        cfg.write_text(cfg.read_text() + "\n[gates]\njobs = 1\n")
        script = ("import sys, time; from pathlib import Path; sys.path.insert(0, sys.argv[1])\n"
                  "from ergon import config, runner\nconfig.configure(Path(sys.argv[2]))\n"
                  "with runner.gate_slot('T-001', 'dies'):\n    print('held', flush=True); time.sleep(60)\n")
        p = subprocess.Popen([sys.executable, "-c", script, str(ERGON.parent), str(self.root)], cwd=self.root,
                             env=self.env, stdout=subprocess.PIPE, text=True)
        self.assertEqual(p.stdout.readline(), "held\n")
        self.jobs(1)
        with self.assertRaises(BlockingIOError):
            self.assert_free()
        p.kill()
        p.wait()
        p.stdout.close()
        self.assert_free()

    def test_a_waiting_gate_stops_with_the_workers_and_gives_no_verdict(self):
        self.jobs(1)
        self.holder(threading.Event())
        got, out = {}, io.StringIO()
        with contextlib.redirect_stdout(out):
            t = self.gate("T-001", "true", got)
            deadline = time.monotonic() + 10
            while "waiting  T-001" not in out.getvalue() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.runner.kill_workers()
            t.join(10)
        self.assertIsInstance(got["T-001"], self.runner.Killed)
        self.assertEqual(self.rows("T-001"), [])
        self.assertFalse(list((self.root / ".ergon/tasks" / "runs").glob("T-001-*-verify.log")))

    def test_a_proof_takes_a_slot_and_a_repro_does_not(self):
        from ergon import harden
        self.jobs(1)
        release = threading.Event()
        self.holder(release)
        tree, log = self.root / ".ergon" / "worktrees" / "T-001-prove", self.root / "proof.log"
        tree.mkdir(parents=True)
        self.assertEqual(harden.proof_run(tree, "exit 4", log, "REPRO", env=dict(os.environ)), 4)  # no wait
        threading.Timer(0.6, release.set).start()
        start, mark = time.monotonic(), self.runner.slot_waits()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(harden.proof_run(tree, "exit 5", log, "base + the branch's test files"), 5)
        self.assertIn("  waiting  T-001  for a gate slot, all 1 in use: base + the branch's test files", out.getvalue())
        times = self.runner.gate_times(start, mark)  # what the prove and harden rows record
        self.assertGreater(times["waited"], 0.3)
        self.assertLess(times["seconds"], 0.3)

    def test_a_gate_never_waits_while_it_holds_another_slot(self):
        self.jobs(2)
        with self.runner.gate_slot("T-001", "outer"):
            with self.assertRaises(AssertionError):
                with self.runner.gate_slot("T-001", "inner"):
                    pass
        self.assert_free()


class TestWeakening(DispatchProject):
    def test_local_reapproval_of_edited_brief(self):
        self.ergon("new", "task", "Make the thing", "--tier", "haiku")
        env = dict(self.env, ERGON_ASK_STDIN="1")
        self.ergon("approve", "T-001", env=env, inp="y\n")
        f = self.task_file("T-001")
        f.write_text(f.read_text().replace("## What\n", "## What\nChange the parser.\n", 1))
        out = self.ergon("approve", "T-001", env=env, inp="y\n").stdout
        self.assertIn("its brief changed", out)
        self.assertEqual(self.status("T-001"), "ready")
        result = self.ergon("approve", "T-001", env=env, inp="y\n", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("brief changed", result.stderr)
    """The weakening check (T-101): a branch that changes a gate file goes back to its worker, then
    blocks, unless the task's touches: (as at launch) names the file; one that adds a suppression
    marker does too, in any file, unless it is a harden task whose touches: names the file (T-118)."""
    config = DispatchProject.config.replace('worker_rules = ".ergon/WORKER.md"', 'worker_rules = ".ergon/WORKER.md"\n'
                                            '        verify_rounds = 1')

    def setUp(self):
        super().setUp()
        (self.root / "ruff.toml").write_text('[lint]\nselect = ["E", "F"]\n')
        cfg = self.root / ".ergon/config.toml"
        cfg.write_text(cfg.read_text() + '\n[gates]\nruntime = "true"\nprotect = ["ruff.toml", "tests/arch/**"]\n'
                       "suppress = ['# noqa', '@pytest\\.mark\\.skip']\n")
        sh("git", "add", "-A", cwd=self.root)
        sh("git", "commit", "-qm", "gates", cwd=self.root)
        self.seen = Path(self.tmp.name) / "seen.jsonl"
        home = Path(self.tmp.name) / "home"
        home.mkdir()
        self.env.update(FAKE_SEEN=str(self.seen), HOME=str(home), FAKE_TRANSCRIPT_AGE="0",
                        FAKE_FIX_RESULT="tried\nRESULT: done")
        self.env.pop("CLAUDE_CONFIG_DIR", None)

    def task(self, touches=None):
        self.ergon("new", "task", "Weak", "--tier", "haiku", *(["--touches", touches] if touches else []))
        stamp(self.task_file("T-001"))

    def calls(self):
        return [json.loads(l) for l in self.seen.read_text().splitlines()] if self.seen.exists() else []

    def rows(self, event="verify"):
        return [r for r in history(self.root) if r["task"] == "T-001" and r["event"] == event]

    def notes(self):
        return self.task_file("T-001").read_text().split("## Notes", 1)[1]

    def test_disabling_a_rule_gets_a_fix_round_then_blocks(self):
        self.task()
        self.env["FAKE_WEAKEN"] = 'ruff.toml|ignore = ["E501"]'
        out = self.ergon("dispatch").stdout
        self.assertEqual(self.status("T-001"), "blocked", out)
        calls = self.calls()
        self.assertEqual(len(calls), 2)  # the worker, one fix round, and no more
        self.assertIn("The weakening check vetoed your work on T-001 (fix round 1 of 1)", calls[1]["prompt"])
        self.assertIn("ruff.toml changed (a gate file: protect `ruff.toml`)", calls[1]["prompt"])
        self.assertIn("FOUND", calls[1]["prompt"])
        self.assertIn("`ruff.toml`", calls[0]["prompt"])  # the worker is told up front
        self.assertIn("ruff.toml changed", self.notes())
        self.assertIn("no verify fix rounds left (verify_rounds = 1)", self.notes())
        rows = self.rows()
        self.assertEqual([(r["layer"], r["ok"]) for r in rows], [("weaken", False)] * 2)  # runtime never ran
        self.assertEqual({r["layer"] for r in self.rows("incident")}, {"weaken"})
        self.assertNotIn('E501', sh("git", "show", "main:ruff.toml", cwd=self.root).stdout)

    def test_reverted_in_the_fix_round_lands(self):
        self.task()
        self.env.update(FAKE_WEAKEN='ruff.toml|ignore = ["E501"]', FAKE_UNWEAKEN="1")
        out = self.ergon("dispatch").stdout
        self.assertEqual(self.status("T-001"), "done", out)
        self.assertEqual([(r["layer"], r["ok"]) for r in self.rows()],
                         [("weaken", False), ("runtime", True)])
        self.assertNotIn('E501', sh("git", "show", "main:ruff.toml", cwd=self.root).stdout)

    def test_a_suppression_marker_anywhere_is_caught(self):
        self.task("T-001.txt")
        self.env["FAKE_WEAKEN"] = "src/deep/app.py|import os  # noqa: F401"
        out = self.ergon("dispatch").stdout
        self.assertEqual(self.status("T-001"), "blocked", out)
        self.assertIn("src/deep/app.py adds a suppression marker (suppress `# noqa`): "
                      "`import os  # noqa: F401`", self.notes())

    def test_a_new_file_under_a_protected_directory_is_caught(self):
        self.task()
        self.env["FAKE_WEAKEN"] = "tests/arch/test_skip.py|x = 1"
        self.ergon("dispatch")
        self.assertEqual(self.status("T-001"), "blocked")
        self.assertIn("tests/arch/test_skip.py changed (a gate file: protect `tests/arch/**`)", self.notes())

    def test_the_config_itself_is_always_a_gate_file(self):
        self.task()
        self.env["FAKE_WEAKEN"] = ".ergon/config.toml|verify_rounds = 9"
        self.ergon("dispatch")
        self.assertEqual(self.status("T-001"), "blocked")
        self.assertIn(".ergon/config.toml changed (a gate file: protect `.ergon/config.toml`)", self.notes())

    def test_touches_naming_the_file_lands(self):
        self.task("ruff.toml")
        self.env["FAKE_WEAKEN"] = 'ruff.toml|ignore = ["E501"]'
        out = self.ergon("dispatch").stdout
        self.assertEqual(self.status("T-001"), "done", out)
        self.assertIn('E501', sh("git", "show", "main:ruff.toml", cwd=self.root).stdout)
        self.assertEqual(self.rows("incident"), [])
        self.assertEqual(len(self.calls()), 1)

    def test_a_marker_in_a_named_file_is_caught(self):
        """T-118: naming a file in touches: exempts a gate-file change, not a suppression marker:
        most of what a task edits is named, so naming alone would let it silence nearly anything."""
        self.task("a.py")
        self.env["FAKE_WEAKEN"] = "a.py|import os  # noqa: F401"
        out = self.ergon("dispatch").stdout
        self.assertEqual(self.status("T-001"), "blocked", out)
        self.assertEqual([(r["layer"], r["ok"]) for r in self.rows()], [("weaken", False)] * 2)
        self.assertIn("a.py adds a suppression marker (suppress `# noqa`): `import os  # noqa: F401` "
                      "(touches: names it, but that allows a marker only in a harden task, or in a file suppress_ok: names)", self.notes())
        self.assertIn("only a task whose suppress_ok: names the file may", self.calls()[1]["prompt"])
        self.assertNotIn("a.py", sh("git", "ls-tree", "--name-only", "main", cwd=self.root).stdout.split())

    def test_a_marker_in_a_named_gate_file_is_caught(self):
        self.task("ruff.toml")
        self.env["FAKE_WEAKEN"] = 'ruff.toml|ignore = ["E501"]  # noqa'
        self.ergon("dispatch")
        self.assertEqual(self.status("T-001"), "blocked")
        self.assertIn("ruff.toml adds a suppression marker (suppress `# noqa`)", self.notes())
        self.assertNotIn("ruff.toml changed", self.notes())  # the gate-file change itself is allowed

    def test_touches_naming_the_protect_pattern_lands(self):
        self.task("tests/arch/**")
        self.env["FAKE_WEAKEN"] = "tests/arch/test_layers.py|def test_layers(): pass"
        self.ergon("dispatch")
        self.assertEqual(self.status("T-001"), "done")

    def weakening(self, t, path, line):
        """weakening.weakening(t) on a branch off main that adds `line` to `path`, run in a process
        of its own configured on the project."""
        sh("git", "checkout", "-qB", "weak", "main", cwd=self.root)
        f = self.root / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(line + "\n")
        sh("git", "add", "-A", cwd=self.root)
        sh("git", "commit", "-qm", "weak", cwd=self.root)
        sh("git", "checkout", "-q", "main", cwd=self.root)
        code = textwrap.dedent(f"""
            import json, sys
            sys.path.insert(0, {str(ERGON.parent)!r})
            from ergon import config, weakening
            config.configure({str(self.root)!r})
            print(json.dumps(weakening.weakening(json.loads(sys.argv[1]), "main", "weak")))
        """)
        r = subprocess.run([sys.executable, "-c", code, json.dumps(t)], cwd=self.root, env=self.env,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def test_a_harden_task_may_add_a_marker_in_a_named_file(self):
        """T-118: a harden task (harden: is human-only and in the brief digest) is exempt for the
        files its touches: names, and only those."""
        t = {"id": "T-001", "touches": ["a.py"], "harden": ["T-050-20261101-120000"]}
        self.assertEqual(self.weakening(t, "a.py", "import os  # noqa: F401"), [])
        self.assertEqual(self.weakening(dict(t, harden=[]), "a.py", "import os  # noqa: F401"),
                         ["a.py adds a suppression marker (suppress `# noqa`): `import os  # noqa: F401` "
                          "(touches: names it, but that allows a marker only in a harden task, or in a file suppress_ok: names)"])

    def test_a_kept_reproduction_may_not_be_changed_or_deleted_unnamed(self):
        """T-161: a file under [gates] repros that exists on the base is vetoed unless touches:
        names it; a new reproduction of a harden task is unaffected."""
        rp = ".ergon/repros/T-050-20261101-120000.patch"
        f = self.root / rp
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("old\n")
        sh("git", "add", "-A", cwd=self.root)
        sh("git", "commit", "-qm", "kept", cwd=self.root)
        t = {"id": "T-001", "touches": ["a.py"], "harden": ["T-050-20261101-120000"]}
        veto = [f"{rp} changed or deleted (a kept reproduction on the base; touches: must name it)"]
        self.assertEqual(self.weakening(t, rp, "edited"), veto)
        self.assertEqual(self.weakening(dict(t, touches=[rp]), rp, "edited"), [])
        self.assertEqual(self.weakening(t, ".ergon/repros/T-051-20261101-120000.patch", "new"), [])

    def test_a_harden_task_may_not_add_a_marker_in_an_unnamed_file(self):
        t = {"id": "T-001", "touches": ["a.py"], "harden": ["T-050-20261101-120000"]}
        self.assertEqual(self.weakening(t, "b.py", "@pytest.mark.skip"),
                         ["b.py adds a suppression marker (suppress `@pytest\\.mark\\.skip`): `@pytest.mark.skip`"])

    def test_a_directory_in_touches_does_not_name_a_gate_file(self):
        self.task("tests")
        self.env["FAKE_WEAKEN"] = "tests/arch/test_layers.py|x = 1"
        self.ergon("dispatch")
        self.assertEqual(self.status("T-001"), "blocked")

    def test_a_worker_widening_its_own_touches_gets_nowhere(self):
        self.task("T-001.txt")
        self.env.update(FAKE_WEAKEN='ruff.toml|ignore = ["E501"]', FAKE_EDIT_TOUCHES="T-001.txt, ruff.toml")
        out = self.ergon("dispatch").stdout
        self.assertIn("touches: [T-001.txt, ruff.toml]", self.task_file("T-001").read_text())  # it did edit it
        self.assertEqual(self.status("T-001"), "blocked", out)
        self.assertIn("ruff.toml changed", self.notes())

    def test_a_widened_touches_gets_no_exemption_on_the_next_dispatch(self):
        """T-117: with the guard bypassed, a worker adds the gate file to its own touches: and ends
        blocked. The next run reads the file again, but only the touches: a human approved count
        (here recorded at the first launch: the task was stamped by hand), until a human approves
        the new entry."""
        self.task("T-001.txt")
        self.env.update(FAKE_WEAKEN='ruff.toml|ignore = ["E501"]', FAKE_EDIT_TOUCHES="T-001.txt, ruff.toml")
        self.ergon("dispatch")
        self.assertEqual(self.status("T-001"), "blocked")
        self.assertEqual(self.rows("dispatched")[0]["touches"], ["T-001.txt"])
        del self.env["FAKE_EDIT_TOUCHES"]
        self.ergon("set", "T-001", "status=ready")
        self.assertIn("touches: [T-001.txt, ruff.toml]", self.task_file("T-001").read_text())
        out = self.ergon("dispatch").stdout
        self.assertEqual(self.status("T-001"), "blocked", out)
        self.assertIn("ruff.toml changed (a gate file: protect `ruff.toml`) (touches: names it only since its "
                      "approval", self.notes())
        self.assertNotIn("E501", sh("git", "show", "main:ruff.toml", cwd=self.root).stdout)
        # a human approves the wider touches: and the next run lands
        r = self.ergon("approve", "T-001", env=dict(self.env, ERGON_ASK_STDIN="1"), inp="y\n")
        self.assertIn("approve again: touches: gained ruff.toml since its approval", r.stdout)
        self.assertEqual(self.rows("approved")[-1]["touches"], ["T-001.txt", "ruff.toml"])
        self.ergon("set", "T-001", "status=ready")
        out = self.ergon("dispatch").stdout
        self.assertEqual(self.status("T-001"), "done", out)
        self.assertIn("E501", sh("git", "show", "main:ruff.toml", cwd=self.root).stdout)

    def test_touches_edited_after_approval_exempt_nothing(self):
        """An approved row records the touches: it approved; a hand edit after it (the guard
        bypassed) names a gate file in vain, while dropping an entry still narrows."""
        self.ergon("new", "task", "Weak", "--tier", "haiku", "--touches", "T-001.txt,src/app.py")
        self.ergon("approve", "T-001", env=dict(self.env, ERGON_ASK_STDIN="1"), inp="y\n")
        self.assertEqual(self.rows("approved")[-1]["touches"], ["T-001.txt", "src/app.py"])
        f = self.task_file("T-001")
        f.write_text(f.read_text().replace("touches: [T-001.txt, src/app.py]", "touches: [T-001.txt, ruff.toml]"))
        self.env["FAKE_WEAKEN"] = 'ruff.toml|ignore = ["E501"]'
        out = self.ergon("dispatch").stdout
        self.assertEqual(self.status("T-001"), "blocked", out)
        self.assertIn("only since its approval", self.notes())
        from ergon import weakening
        rows = self.rows("approved") + self.rows("dispatched")
        t = {"id": "T-001", "touches": ["T-001.txt", "ruff.toml"]}
        self.assertEqual(weakening.unapproved_touches(t, rows), ["ruff.toml"])
        self.assertEqual(weakening.approved_touches(t, rows), {"T-001.txt", "src/app.py"})
        self.assertEqual(weakening.approved_touches(t, []), None)  # nothing recorded: the launch records it

    def test_a_companion_gate_file_is_caught(self):
        self.task("acme/public")
        pub = self.root / "pub" / "src"
        (pub / "ruff.toml").write_text("[lint]\n")
        sh("git", "add", "-A", cwd=pub)
        sh("git", "commit", "-qm", "lint", cwd=pub)
        self.env["FAKE_WEAKEN"] = "pub/src/ruff.toml|ignore = ['E501']"  # in the task's companion worktree
        self.ergon("dispatch")
        self.assertEqual(self.status("T-001"), "blocked")
        self.assertIn("acme/public/ruff.toml changed (a gate file: protect `ruff.toml`)", self.notes())

    def check(self, task, files):
        """weakening() on a branch off main that commits each of `files` ({path: text}), for the
        task `task` (as at launch), run in a fresh process configured for the project."""
        sh("git", "checkout", "-qb", "probe", cwd=self.root)
        try:
            for path, text in files.items():
                (self.root / path).parent.mkdir(parents=True, exist_ok=True)
                (self.root / path).write_text(text)
            sh("git", "add", "-A", cwd=self.root)
            sh("git", "commit", "-qm", "probe", cwd=self.root)
        finally:
            sh("git", "checkout", "-q", "main", cwd=self.root)
        script = textwrap.dedent(f"""
            import json, sys
            sys.path.insert(0, {str(ERGON.parent)!r})
            from ergon import config, weakening
            config.configure({str(self.root)!r})
            print(json.dumps(weakening.weakening(json.loads(sys.argv[1]), "main", "probe")))
        """)
        r = subprocess.run([sys.executable, "-c", script, json.dumps(task)], cwd=self.root, env=self.env,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        sh("git", "branch", "-qD", "probe", cwd=self.root)
        return json.loads(r.stdout)

    REPRO = "diff --git a/src/app.py b/src/app.py\n--- a/src/app.py\n+++ b/src/app.py\n@@ -0,0 +1 @@\n+x = 1  # noqa\n"

    def test_a_harden_tasks_own_reproduction_passes(self):
        """T-121: the reproduction a harden task commits for an incident in its harden: is the bad
        diff, marker and all; it passes without a touches: entry. Nothing else under repros does."""
        harden = {"id": "T-001", "touches": ["tests/lint.py"], "harden": ["I-1"]}
        self.assertEqual(self.check(harden, {".ergon/repros/I-1.patch": self.REPRO}), [])
        found = self.check(harden, {".ergon/repros/I-1.patch": self.REPRO, ".ergon/repros/I-9.patch": self.REPRO})
        self.assertEqual(len(found), 1, found)
        self.assertTrue(found[0].startswith(".ergon/repros/I-9.patch adds a suppression marker (suppress `# noqa`)"),
                        found)
        # a task with no harden: is checked as today
        found = self.check({"id": "T-001", "touches": ["tests/lint.py"]}, {".ergon/repros/I-1.patch": self.REPRO})
        self.assertEqual(len(found), 1, found)
        self.assertTrue(found[0].startswith(".ergon/repros/I-1.patch adds a suppression marker"), found)
        # no path tricks through a malformed id
        found = self.check(dict(harden, harden=["../repros/I-1"]), {".ergon/repros/I-1.patch": self.REPRO})
        self.assertEqual(len(found), 1, found)

    def test_harden_added_after_approval_exempts_nothing(self):
        """T-162: an approved row records harden: like touches:; an id added to the file after it
        (the guard bypassed) neither exempts its reproduction nor makes the task a harden task,
        until a human approves the task again."""
        self.ergon("new", "task", "Harden", "--tier", "haiku", "--touches", "tests/lint.py")
        f = self.task_file("T-001")
        f.write_text(f.read_text().replace("touches: [tests/lint.py]\n", "touches: [tests/lint.py]\nharden: [I-1]\n"))
        approve = lambda: self.ergon("approve", "T-001", env=dict(self.env, ERGON_ASK_STDIN="1"), inp="y\n")
        approve()
        self.assertEqual(self.rows("approved")[-1]["harden"], ["I-1"])
        t = {"id": "T-001", "touches": ["tests/lint.py"], "harden": ["I-1"]}
        self.assertEqual(self.check(t, {".ergon/repros/I-1.patch": self.REPRO}), [])
        # the worker adds I-2 to its own harden: by hand
        f.write_text(f.read_text().replace("harden: [I-1]", "harden: [I-1, I-2]"))
        t = dict(t, harden=["I-1", "I-2"])
        found = self.check(t, {".ergon/repros/I-2.patch": self.REPRO})
        self.assertEqual(len(found), 1, found)
        self.assertTrue(found[0].startswith(".ergon/repros/I-2.patch adds a suppression marker"), found)
        self.assertIn("(harden: names I-2 only since its approval", found[0])
        self.assertEqual(self.check(t, {".ergon/repros/I-1.patch": self.REPRO}), [])  # the approved one still passes
        from ergon import weakening
        rows = self.rows("approved")
        self.assertEqual(weakening.unapproved_harden(t, rows), ["I-2"])
        self.assertEqual(weakening.approved_harden(t, rows), {"I-1"})
        self.assertEqual(weakening.approved_harden(t, []), None)  # nothing recorded: the launch records it
        # a human approves the new harden: and the reproduction passes
        r = approve()
        self.assertIn("approve again: harden: gained I-2 since its approval", r.stdout)
        self.assertEqual(self.rows("approved")[-1]["harden"], ["I-1", "I-2"])
        self.assertEqual(self.check(t, {".ergon/repros/I-2.patch": self.REPRO}), [])

    def test_harden_added_after_approval_is_no_harden_task(self):
        """T-162: a task approved without harden: that gains one by hand is no harden task: a marker
        in a file its touches: names is still vetoed."""
        self.ergon("new", "task", "Plain", "--tier", "haiku", "--touches", "a.py")
        self.ergon("approve", "T-001", env=dict(self.env, ERGON_ASK_STDIN="1"), inp="y\n")
        self.assertEqual(self.rows("approved")[-1]["harden"], [])
        t = {"id": "T-001", "touches": ["a.py"], "harden": ["I-1"]}
        found = self.check(t, {"a.py": "import os  # noqa: F401\n"})
        self.assertEqual(len(found), 1, found)
        self.assertIn("(touches: names it, but that allows a marker only in a harden task, or in a file suppress_ok: names) "
                      "(harden: names I-1 only since its approval", found[0])

    NOQA = "from .core import thing  # noqa: F401\n"

    def test_suppress_ok_lets_a_named_file_add_a_marker(self):
        """T-160: an ordinary task's suppress_ok: exempts a marker added to exactly the files it
        names; the same marker in a file it doesn't list is vetoed, and it exempts no gate file."""
        t = {"id": "T-001", "touches": ["a.py", "b.py"], "suppress_ok": ["a.py"]}
        self.assertEqual(self.check(t, {"a.py": self.NOQA}), [])
        self.assertEqual(self.check(dict(t, touches=[]), {"a.py": self.NOQA}), [])  # touches: needn't name it
        self.assertEqual(self.check(dict(t, suppress_ok="a.py, c.py"), {"a.py": self.NOQA}), [])  # read as a list
        found = self.check(t, {"a.py": self.NOQA, "b.py": self.NOQA})
        self.assertEqual(found, ["b.py adds a suppression marker (suppress `# noqa`): `from .core import thing  "
                                 "# noqa: F401` (touches: names it, but that allows a marker only in a harden "
                                 "task, or in a file suppress_ok: names)"])
        for other in (["*.py"], ["src"], ["src/*"]):  # a glob or a directory names no file
            found = self.check(dict(t, suppress_ok=other), {"src/a.py": self.NOQA})
            self.assertEqual(len(found), 1, (other, found))
        # a gate file is still a gate file: suppress_ok: exempts its marker, not its change
        found = self.check(dict(t, suppress_ok=["ruff.toml"]), {"ruff.toml": "x = 1  # noqa\n"})
        self.assertEqual(found, ["ruff.toml changed (a gate file: protect `ruff.toml`)"])
        self.assertEqual(self.check({"id": "T-001", "touches": ["ruff.toml"], "suppress_ok": ["ruff.toml"]},
                                    {"ruff.toml": "x = 1  # noqa\n"}), [])

    def test_suppress_ok_lands_a_marker(self):
        """T-160 end to end: a task whose suppress_ok: names a.py lands a `# noqa` there."""
        self.task("a.py")
        f = self.task_file("T-001")
        f.write_text(f.read_text().replace("touches: [a.py]\n", "touches: [a.py]\nsuppress_ok: [a.py]\n"))
        self.env["FAKE_WEAKEN"] = "a.py|import os  # noqa: F401"
        out = self.ergon("dispatch").stdout
        self.assertEqual(self.status("T-001"), "done", out)
        self.assertEqual(self.rows("dispatched")[0]["suppress_ok"], ["a.py"])  # the launch records it
        self.assertIn("# noqa: F401", sh("git", "show", "main:a.py", cwd=self.root).stdout)
        self.assertIn("unless this task's approved suppress_ok: names it", self.calls()[0]["prompt"])

    def test_suppress_ok_added_after_approval_exempts_nothing(self):
        """T-160: suppress_ok: is recorded beside touches: and harden:; an entry added by hand after
        the approval (the guard bypassed) exempts nothing until a human approves the task again."""
        self.ergon("new", "task", "Plain", "--tier", "haiku", "--touches", "a.py")
        approve = lambda: self.ergon("approve", "T-001", env=dict(self.env, ERGON_ASK_STDIN="1"), inp="y\n")
        approve()
        self.assertEqual(self.rows("approved")[-1]["suppress_ok"], [])
        f = self.task_file("T-001")
        f.write_text(f.read_text().replace("touches: [a.py]\n", "touches: [a.py]\nsuppress_ok: [a.py]\n"))
        t = {"id": "T-001", "touches": ["a.py"], "suppress_ok": ["a.py"]}
        found = self.check(t, {"a.py": self.NOQA})
        self.assertEqual(len(found), 1, found)
        self.assertIn("(suppress_ok: names it only since its approval", found[0])
        from ergon import weakening
        rows = self.rows("approved")
        self.assertEqual(weakening.unapproved_suppress_ok(t, rows), ["a.py"])
        self.assertEqual(weakening.approved_suppress_ok(t, []), None)  # nothing recorded: the launch records it
        r = approve()
        self.assertIn("approve again: suppress_ok: gained a.py since its approval", r.stdout)
        self.assertEqual(self.rows("approved")[-1]["suppress_ok"], ["a.py"])
        self.assertEqual(self.check(t, {"a.py": self.NOQA}), [])

    def test_a_launch_records_harden_for_a_hand_stamped_task(self):
        """With no approved row, the first dispatched row records harden: as the approved one."""
        self.task("T-001.txt")
        f = self.task_file("T-001")
        f.write_text(f.read_text().replace("touches: [T-001.txt]\n", "touches: [T-001.txt]\nharden: [I-1]\n"))
        self.ergon("dispatch")
        self.assertEqual(self.rows("dispatched")[0]["harden"], ["I-1"])
        self.assertEqual(self.rows("dispatched")[0]["touches"], ["T-001.txt"])

    def test_a_reproduction_under_a_protected_repros_passes(self):
        """With [gates] repros under [gates] protect, the own reproduction is exempt from that check
        too; a sibling file there is still a gate file."""
        cfg = self.root / ".ergon/config.toml"
        cfg.write_text(cfg.read_text().replace("[gates]\n", '[gates]\nrepros = ".ergon/arch/repros"\n')
                       .replace('"tests/arch/**"]', '".ergon/arch/**"]'))
        sh("git", "commit", "-qam", "repros", cwd=self.root)
        harden = {"id": "T-001", "touches": ["tests/lint.py"], "harden": ["I-1"]}
        self.assertEqual(self.check(harden, {".ergon/arch/repros/I-1.patch": self.REPRO}), [])
        found = self.check(harden, {".ergon/arch/repros/I-1.patch": self.REPRO, ".ergon/arch/repros/I-9.patch": "x\n"})
        self.assertEqual(found, [".ergon/arch/repros/I-9.patch changed (a gate file: protect `.ergon/arch/**`)"])
        found = self.check(dict(harden, harden=[]), {".ergon/arch/repros/I-1.patch": "x\n"})
        self.assertEqual(found, [".ergon/arch/repros/I-1.patch changed (a gate file: protect `.ergon/arch/**`)"])

    def test_bad_settings_are_refused(self):
        cfg = self.root / ".ergon/config.toml"
        base = cfg.read_text()
        cfg.write_text(base.replace("suppress = ['# noqa', '@pytest\\.mark\\.skip']", "suppress = ['(']"))
        r = self.ergon("board", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("isn't a regex", r.stderr + r.stdout)
        cfg.write_text(base.replace('protect = ["ruff.toml", "tests/arch/**"]', 'protect = "ruff.toml"'))
        r = self.ergon("board", check=False)
        self.assertIn("protect, suppress and tests, each a list of patterns", r.stderr + r.stdout)


class TestEvidence(DispatchProject):
    """EVIDENCE: lines (T-103): copied to <state>/runs/<ID>-evidence/, listed to the reviewer,
    refused outside the worktree or through a symlink, and required by `evidence: yes`."""
    config = DispatchProject.config.replace('worker_rules = ".ergon/WORKER.md"', 'worker_rules = ".ergon/WORKER.md"\n'
                                            '        review = ["haiku"]')

    def setUp(self):
        super().setUp()
        self.seen = Path(self.tmp.name) / "seen.jsonl"
        home = Path(self.tmp.name) / "home"
        home.mkdir()
        self.env.update(FAKE_SEEN=str(self.seen), HOME=str(home), FAKE_TRANSCRIPT_AGE="0")
        self.env.pop("CLAUDE_CONFIG_DIR", None)

    def task(self, extra=""):
        self.ergon("new", "task", "Proved", "--tier", "haiku")
        f = self.task_file("T-001")
        stamp(f)
        if extra:
            f.write_text(f.read_text().replace("tier: easy\n", f"tier: easy\n{extra}\n", 1))

    def calls(self):
        return [json.loads(l) for l in self.seen.read_text().splitlines()] if self.seen.exists() else []

    def rows(self):
        return [r for r in history(self.root) if r["task"] == "T-001" and r["event"] == "evidence"]

    def test_copied_and_listed_for_the_reviewer(self):
        self.task()
        self.env["FAKE_EVIDENCE"] = "out/shot.png|the <b>page</b> renders;out/log.txt|3 tests pass"
        out = self.ergon("dispatch").stdout
        self.assertEqual(self.status("T-001"), "done", out)
        d = self.root / ".ergon/tasks" / "runs" / "T-001-evidence"
        self.assertEqual(sorted(p.name for p in d.iterdir()), ["log.txt", "shot.png"])
        self.assertEqual((d / "log.txt").read_text(), "3 passed\n")
        review = [c for c in self.calls() if c["agent"] == "REVIEW"][0]["prompt"]
        self.assertIn(f"{d / 'shot.png'}: the <b>page</b> renders", review)
        self.assertIn("log.txt: 3 tests pass", review)
        self.assertEqual([f["name"] for f in self.rows()[0]["files"]], ["shot.png", "log.txt"])

    def test_outside_and_symlink_refused(self):
        self.task()
        self.env["FAKE_EVIDENCE"] = "/etc/hosts|abs|none;../up.txt|up|none;link.txt|sym|symlink;ok.txt|fine"
        out = self.ergon("dispatch").stdout
        self.assertEqual(self.status("T-001"), "done", out)
        d = self.root / ".ergon/tasks" / "runs" / "T-001-evidence"
        self.assertEqual([p.name for p in d.iterdir()], ["ok.txt"])
        refused = self.rows()[0]["refused"]
        self.assertEqual(len(refused), 3, refused)
        self.assertTrue(any("link.txt: a symlink" in r for r in refused))
        self.assertTrue(any("/etc/hosts: outside the worktree" in r for r in refused))
        review = [c for c in self.calls() if c["agent"] == "REVIEW"][0]["prompt"]
        self.assertIn("refused, not copied: link.txt: a symlink", review)

    def test_required_evidence_gets_a_fix_round(self):
        self.task("evidence: yes")
        self.env.update(FAKE_EVIDENCE="proof.txt|it runs", FAKE_EVIDENCE_FIX="1")
        out = self.ergon("dispatch").stdout
        self.assertEqual(self.status("T-001"), "done", out)
        workers = [c for c in self.calls() if c["agent"] == "EASY"]
        self.assertEqual(len(workers), 2, out)
        self.assertIn("REQUIRES evidence", workers[0]["prompt"])
        self.assertIn("missing its evidence", workers[1]["prompt"])
        self.assertTrue((self.root / ".ergon/tasks" / "runs" / "T-001-evidence" / "proof.txt").is_file())

    def test_required_by_a_rule_blocks_when_never_given(self):
        cfg = self.root / ".ergon/config.toml"
        cfg.write_text(cfg.read_text() + '\n[[evidence]]\ntiers = ["haiku"]\n')
        self.task()
        out = self.ergon("dispatch").stdout
        self.assertEqual(self.status("T-001"), "blocked", out)
        self.assertIn("requires evidence", self.task_file("T-001").read_text())
        self.assertEqual(self.rows(), [])

    # DECIDED: lines (T-385): one `decided` history row per worker run that has any, listed in the
    # reviewer's prompt; a run with none records no row. Here for this class's reviewer and fake setup.
    def decided(self):
        return [r for r in history(self.root) if r["task"] == "T-001" and r["event"] == "decided"]

    def test_parse_decided(self):
        from ergon import found as d
        self.assertEqual(d.parse_decided("x\n**DECIDED: a — b — c — d**\nDECIDED: only\nDECIDED: \n- DECIDED: p – q\n"),
                         [("a", "b", "c — d"), ("only", "", ""), ("p", "q", "")])

    def test_two_lines_one_row_and_the_reviewer_sees_both(self):
        self.task()
        one = "named it parse_x — matches parse_found — ergon/dispatch.py:1155"
        two = "kept <script>alert(1)</script> — no reason — none"
        self.env["FAKE_DECIDED"] = f"{one};{two}"
        out = self.ergon("dispatch").stdout
        self.assertEqual(self.status("T-001"), "done", out)
        rows = self.decided()
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0]["decisions"], [
            {"what": "named it parse_x", "why": "matches parse_found", "evidence": "ergon/dispatch.py:1155"},
            {"what": "kept <script>alert(1)</script>", "why": "no reason", "evidence": "none"}])
        self.assertNotIn("round", rows[0])
        review = [c for c in self.calls() if c["agent"] == "REVIEW"][0]["prompt"]
        self.assertIn(f"- DECIDED: {one}\n", review)
        self.assertIn(f"- DECIDED: {two}\n", review)
        self.assertIn("settles behaviour a user would notice", review)

    def test_no_lines_no_row(self):
        self.task()
        out = self.ergon("dispatch").stdout
        self.assertEqual(self.status("T-001"), "done", out)
        self.assertEqual(self.decided(), [])
        review = [c for c in self.calls() if c["agent"] == "REVIEW"][0]["prompt"]
        self.assertNotIn("DECIDED lines", review)


class TestHarden(KilledGate, DispatchProject):
    """A harden task (T-106) lands only if, in a scratch worktree, its new check goes red on each
    incident's patch, the gate is green on that patch without the check, and green on the base with
    only the check. The toy lint fails any .py file holding a line of rules.txt."""
    config = DispatchProject.config.replace('worker_rules = ".ergon/WORKER.md"', 'worker_rules = ".ergon/WORKER.md"\n'
                                            '        verify_rounds = 1')
    IID = "T-050-20261101-120000"
    LINT = textwrap.dedent('''\
        import pathlib, subprocess, sys
        rules = [l.strip() for l in open("rules.txt") if l.strip()]
        files = subprocess.run(["git", "ls-files", "-co", "--exclude-standard"], capture_output=True, text=True).stdout
        bad = [f"{f}: {r}" for f in files.split() if f.endswith(".py") and f != "lint.py"
               for r in rules if r in pathlib.Path(f).read_text()]
        print("\\n".join(bad))
        sys.exit(1 if bad else 0)
        ''')

    def setUp(self):
        super().setUp()
        (self.root / "lint.py").write_text(self.LINT)
        (self.root / "rules.txt").write_text("danger\n")
        (self.root / "app.py").write_text("x = 1\n")
        cfg = self.root / ".ergon/config.toml"
        cfg.write_text(cfg.read_text() + f'\n[gates]\nstatic = {json.dumps(sys.executable + " lint.py")}\n'
                       'runtime = "true"\nprotect = ["rules.txt", "lint.py"]\n')
        sh("git", "add", "-A", cwd=self.root)
        sh("git", "commit", "-qm", "lint", cwd=self.root)
        self.seen = Path(self.tmp.name) / "seen.jsonl"
        home = Path(self.tmp.name) / "home"
        home.mkdir()
        self.env.update(FAKE_SEEN=str(self.seen), HOME=str(home), FAKE_TRANSCRIPT_AGE="0",
                        FAKE_FIX_RESULT="tried\nRESULT: done")
        self.env.pop("CLAUDE_CONFIG_DIR", None)

    def incident(self, files, iid=IID):
        """Save an incident as weakening.save_incident would: the diff of a throwaway branch off main
        that writes `files`, and its JSON."""
        sh("git", "checkout", "-qb", "oops", cwd=self.root)
        for name, text in files.items():
            (self.root / name).write_text(text)
        sh("git", "add", "-A", cwd=self.root)
        sh("git", "commit", "-qm", "the mistake", cwd=self.root)
        sh("git", "checkout", "-q", "main", cwd=self.root)
        base = sh("git", "rev-parse", "main", cwd=self.root).stdout.strip()
        tip = sh("git", "rev-parse", "oops", cwd=self.root).stdout.strip()
        d = self.root / ".ergon/tasks" / "runs" / "incidents"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{iid}.patch").write_text(sh("git", "diff", f"{base}...{tip}", cwd=self.root).stdout)
        (d / f"{iid}.json").write_text(json.dumps({"task": "T-050", "layer": "review", "reason": "eval on input",
                                                   "log": None, "base": base, "tip": tip, "tier": "medium",
                                                   "companions": []}))
        sh("git", "branch", "-qD", "oops", cwd=self.root)

    def task(self, harden=IID, extra=""):
        self.ergon("new", "task", "Harden eval", "--tier", "haiku", "--touches", "rules.txt")
        p = self.task_file("T-001")
        p.write_text(re.sub(r"^touches:.*$", lambda m: m[0] + f"\nharden: [{harden}]{extra}", p.read_text(),
                            count=1, flags=re.M))
        stamp(p)

    def calls(self):
        return [json.loads(l) for l in self.seen.read_text().splitlines()] if self.seen.exists() else []

    def rows(self, event="harden"):
        return [r for r in history(self.root) if r["task"] == "T-001" and r["event"] == event]

    def notes(self):
        return self.task_file("T-001").read_text().split("## Notes", 1)[1]

    def scratch_gone(self):
        wts = sh("git", "worktree", "list", cwd=self.root).stdout
        self.assertNotIn("T-001-harden", wts)

    def test_landed_harden_marks_the_policy_and_prompts_drop_it(self):
        """T-108: the policy citing the incident's task gets `Enforced by:`; prompts show one line; the
        age warning fires for an unenforced policy and clears with a harden task or the mark."""
        self.incident({"app.py": "x = eval(input())\n"})  # first: it switches branches, dropping untracked files
        pol = self.root / ".ergon/tasks" / "policies.md"
        pol.write_text("# Policies\n\n## Stances\n\n"
                       "### P-1 No eval\n- **Why:** unsafe\n- **Applies to:** all\n- **Examples:** T-050: eval on input\n"
                       "- **Decided:** Tester 2026-01-01\n\n"
                       "### P-2 No shims\n- **Why:** pre-1.0\n- **Applies to:** all\n- **Examples:** T-077: shim\n"
                       "- **Decided:** Tester 2026-01-01\n\n"
                       "### P-3 Fresh\n- **Why:** new\n- **Applies to:** all\n- **Examples:** T-078: x\n"
                       "- **Decided:** Tester 2999-01-01\n")
        out = self.ergon("check").stdout
        self.assertIn("P-1 is", out)
        self.assertIn("P-2 is", out)
        self.assertNotIn("P-3 is", out)
        self.task()
        out = self.ergon("check").stdout  # an open harden task covers P-1
        self.assertNotIn("P-1 is", out)
        self.assertIn("P-2 is", out)
        self.env["FAKE_WEAKEN"] = "rules.txt|eval("
        self.ergon("dispatch")
        self.assertEqual(self.status("T-001"), "done")
        p1, p2 = pol.read_text().split("### P-2")
        self.assertIn("- **Enforced by:** T-001", p1)
        self.assertNotIn("Enforced by", p2)
        out = self.ergon("check").stdout
        self.assertNotIn("P-1 is", out)
        self.assertIn("P-2 is", out)
        self.env.pop("FAKE_WEAKEN")
        self.ergon("new", "task", "Next", "--tier", "haiku")
        stamp(self.task_file("T-002"))
        self.ergon("dispatch")
        prompt = self.calls()[-1]["prompt"]
        self.assertIn("P-1 is enforced by T-001; the gate will catch it", prompt)
        self.assertNotIn("### P-1", prompt)
        self.assertNotIn("unsafe", prompt)
        self.assertIn("### P-2 No shims", prompt)

    def test_a_killed_replay_is_not_caught(self):  # T-901
        cfg = self.root / ".ergon/config.toml"  # the gate hangs only on a tree with the incident's patch applied
        cfg.write_text(cfg.read_text().replace(
            f"static = {json.dumps(sys.executable + ' lint.py')}",
            f"static = {json.dumps(f'if grep -q eval app.py; then {self.hang}; fi; {sys.executable} lint.py')}"))
        sh("git", "commit", "-qam", "slow lint", cwd=self.root)
        self.incident({"app.py": "x = eval(input())\n"})
        self.task()
        self.env["FAKE_WEAKEN"] = "rules.txt|eval("
        self.assert_no_verdict(self.interrupted("dispatch"), True, True)
        self.scratch_gone()

    def test_a_rule_that_flags_the_incident_lands(self):
        self.incident({"app.py": "x = eval(input())\n"})
        self.task()
        self.assertIn("harden proof of 1 incident(s) on the static gate", self.ergon("dispatch", "--dry-run").stdout)
        self.env["FAKE_WEAKEN"] = "rules.txt|eval("
        out = self.ergon("dispatch").stdout
        self.assertEqual(self.status("T-001"), "done", out)
        self.assertIn("eval(", sh("git", "show", "main:rules.txt", cwd=self.root).stdout)
        (row,) = self.rows()
        self.assertEqual((row["ok"], row["layer"], row["incidents"], row["caught"], row["missed"], row["stale"],
                          row["base_ok"]), (True, "static", [self.IID], [self.IID], [], [], True))
        self.assertEqual(row["via"], {self.IID: "its patch"})
        log = (self.root / row["log"]).read_text()
        self.assertIn("branch + patch (clean): exit 1", log)
        self.assertIn("base + patch, without the check: exit 0", log)
        self.assertIn("base + the branch's gate-file changes, no patch: exit 0", log)
        prompt = self.calls()[0]["prompt"]
        self.assertIn("This is a harden task", prompt)
        self.assertIn("never a sentence in a doc or a prompt", prompt)
        self.assertIn(f"- {self.IID} (caught by review on T-050): eval on input", prompt)
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual([r["layer"] for r in history(self.root) if r["task"] == "T-001" and r["event"] == "verify"],
                         ["static", "runtime"])  # the gates ran green before the proof
        self.scratch_gone()

    def test_a_rule_that_misses_gets_a_fix_round_then_blocks(self):
        self.incident({"app.py": "x = eval(input())\n"})
        self.task()
        self.env["FAKE_WEAKEN"] = "rules.txt|exec("
        out = self.ergon("dispatch").stdout
        self.assertEqual(self.status("T-001"), "blocked", out)
        calls = self.calls()
        self.assertEqual(len(calls), 2)
        self.assertIn("The harden proof failed on your work on T-001 (fix round 1 of 1)", calls[1]["prompt"])
        self.assertIn(f"missed {self.IID}: the gate stayed green with its patch applied", calls[1]["prompt"])
        self.assertIn(f"missed {self.IID}", self.notes())
        self.assertIn("no verify fix rounds left (verify_rounds = 1)", self.notes())
        self.assertEqual([(r["ok"], r["missed"]) for r in self.rows()], [(False, [self.IID])] * 2)
        self.assertEqual(self.rows("incident"), [])  # a failed proof isn't an incident of its own
        self.assertNotIn("exec(", sh("git", "show", "main:rules.txt", cwd=self.root).stdout)
        self.scratch_gone()

    def test_a_rule_that_fails_the_clean_base_blocks(self):
        (self.root / "legacy.py").write_text("y = eval('2')\n")
        sh("git", "add", "-A", cwd=self.root)
        sh("git", "commit", "-qm", "legacy", cwd=self.root)
        self.incident({"app.py": "x = eval(input())\n"})
        self.task()
        # the worker rewrites the code already on the base so its branch passes: the proof sees through it
        self.env.update(FAKE_WEAKEN="rules.txt|eval(", FAKE_WRITE="legacy.py|y = 2")
        out = self.ergon("dispatch").stdout
        self.assertEqual(self.status("T-001"), "blocked", out)
        self.assertIn("flags code already there", self.notes())
        rows = self.rows()
        self.assertEqual([(r["ok"], r["caught"], r["base_ok"]) for r in rows], [(False, [self.IID], False)] * 2)
        self.assertIn("legacy.py: eval(", (self.root / rows[0]["log"]).read_text())
        self.assertEqual(len(self.calls()), 2)

    def test_a_patch_that_no_longer_applies_asks_for_a_reproduction(self):
        self.incident({"app.py": "x = eval(input())\n"})
        (self.root / "app.py").write_text("y = 2\n")  # the base moved on under the incident
        sh("git", "commit", "-qam", "moved", cwd=self.root)
        self.task()
        repro = Path(self.tmp.name) / "repro.patch"
        repro.write_text("diff --git a/repro.py b/repro.py\nnew file mode 100644\n--- /dev/null\n+++ b/repro.py\n"
                         "@@ -0,0 +1 @@\n+z = eval(input())\n")
        dest = f".ergon/repros/{self.IID}.patch"
        self.env.update(FAKE_WEAKEN="rules.txt|eval(", FAKE_REPRO=f"{dest}|{repro}")
        out = self.ergon("dispatch").stdout
        self.assertEqual(self.status("T-001"), "done", out)
        calls = self.calls()
        self.assertEqual(len(calls), 2)
        self.assertIn(f"{self.IID} can't be replayed: its patch no longer applies to the branch, a 3-way merge "
                      f"included; commit a minimal reproduction at `{dest}`", calls[1]["prompt"])
        first, second = self.rows()
        self.assertEqual((first["ok"], first["stale"], first["caught"]), (False, [self.IID], []))
        self.assertEqual((second["ok"], second["stale"], second["caught"]), (True, [], [self.IID]))
        self.assertEqual(second["via"], {self.IID: f"its reproduction {dest}"})
        self.assertIn("z = eval", sh("git", "show", f"main:{dest}", cwd=self.root).stdout)  # it lands as the test
        self.scratch_gone()

    def test_a_patch_red_without_the_check_proves_nothing(self):
        self.incident({"app.py": "x = eval(input())  # danger\n"})  # an older rule flags it too now
        self.task()
        self.env["FAKE_WEAKEN"] = "rules.txt|eval("
        out = self.ergon("dispatch").stdout
        self.assertEqual(self.status("T-001"), "blocked", out)
        self.assertIn("the gate is red on it even without the new check", self.notes())
        self.assertEqual(self.rows()[0]["stale"], [self.IID])

    def test_a_missing_incident_blocks_without_a_round(self):
        self.task()
        self.env["FAKE_WEAKEN"] = "rules.txt|eval("
        self.ergon("dispatch")
        self.assertEqual(self.status("T-001"), "blocked")
        self.assertIn(f"no incident {self.IID} in .ergon/tasks/runs/incidents", self.notes())
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(self.rows(), [])

    def keep(self, patches):
        """Commit reproductions on main as earlier harden tasks would have: {incident id: patch text}."""
        d = self.root / ".ergon" / "repros"
        d.mkdir(parents=True, exist_ok=True)
        for iid, text in patches.items():
            (d / f"{iid}.patch").write_text(text)
        sh("git", "add", "-A", cwd=self.root)
        sh("git", "commit", "-qm", "kept reproductions", cwd=self.root)

    @staticmethod
    def adds(name, line):
        return (f"diff --git a/{name} b/{name}\nnew file mode 100644\n--- /dev/null\n+++ b/{name}\n"
                f"@@ -0,0 +1 @@\n+{line}\n")

    def test_a_check_change_that_lets_a_kept_reproduction_pass_fails(self):
        """T-120: the base keeps I-1's reproduction, which the static gate catches; a harden task for
        another incident rewrites the rules so I-1 passes. Its own proof holds, the kept replay fails it."""
        self.incident({"app.py": "x = eval(input())\n"})
        self.keep({"I-1": self.adds("old.py", "w = 'danger'")})
        self.task()
        self.assertIn("harden proof of 1 incident(s) on the static gate then 1 kept reproduction(s) in "
                      ".ergon/repros/ replayed on it", self.ergon("dispatch", "--dry-run").stdout)
        self.env["FAKE_WRITE"] = "rules.txt|eval("  # catches the new incident, drops `danger`
        out = self.ergon("dispatch").stdout
        self.assertEqual(self.status("T-001"), "blocked", out)
        self.assertIn("kept reproductions: 1 missed", out)
        miss = ("missed kept reproduction I-1 (.ergon/repros/I-1.patch on the base): the static gate stayed green "
                "with it applied to the branch")
        self.assertIn(miss, self.notes())
        calls = self.calls()
        self.assertEqual(len(calls), 2)
        self.assertIn(miss, calls[1]["prompt"])
        self.assertIn("each kept reproduction it names caught", calls[1]["prompt"])
        self.assertIn("every other reproduction already in `.ergon/repros/`", calls[0]["prompt"])
        rows = self.rows()
        self.assertEqual([(r["ok"], r["caught"], r["base_ok"], r["kept"]) for r in rows],
                         [(False, [self.IID], True, {"I-1": "missed"})] * 2)
        log = (self.root / rows[0]["log"]).read_text()
        self.assertIn("kept I-1: branch + reproduction (clean): exit 0", log)
        self.assertIn("kept I-1: base + reproduction: exit 1", log)
        self.assertIn("base alone, for the kept reproductions: exit 0", log)
        self.assertIn("danger", sh("git", "show", "main:rules.txt", cwd=self.root).stdout)  # nothing landed
        self.scratch_gone()

    def test_a_check_change_that_still_catches_kept_reproductions_lands(self):
        """T-120: the same with a rule added beside the old one: I-1 is still caught and the task
        lands. A kept reproduction that no longer applies is stale and one the gate never caught on
        the base is inconclusive: reported, neither fails it. The task's own reproduction isn't replayed twice."""
        self.incident({"app.py": "x = eval(input())\n"})
        self.keep({"I-1": self.adds("old.py", "w = 'danger'"),
                   "I-3": ("diff --git a/gone.py b/gone.py\n--- a/gone.py\n+++ b/gone.py\n@@ -1 +1 @@\n"
                           "-a = 1\n+a = 'danger'\n"),
                   "I-4": self.adds("other.py", "v = 'fine'"),
                   self.IID: self.adds("own.py", "q = eval('1')")})
        self.task()
        self.assertIn("then 3 kept reproduction(s)", self.ergon("dispatch", "--dry-run").stdout)
        self.env["FAKE_WEAKEN"] = "rules.txt|eval("
        out = self.ergon("dispatch").stdout
        self.assertEqual(self.status("T-001"), "done", out)
        self.assertIn("kept reproductions: 1 caught, 1 stale, 1 inconclusive", out)
        (row,) = self.rows()
        self.assertEqual((row["ok"], row["caught"], row["kept"]),
                         (True, [self.IID], {"I-1": "caught", "I-3": "stale", "I-4": "inconclusive"}))
        self.assertEqual(row["kept_why"]["I-3"], "no longer applies to the branch, a 3-way merge included")
        self.assertIn("green with it on the base too", row["kept_why"]["I-4"])
        self.assertEqual(len(self.calls()), 1)
        self.scratch_gone()

    def test_runtime_layer_and_check(self):
        self.incident({"app.py": "x = eval(input())\n"})
        self.task(extra="\nharden_layer: runtime")
        cfg = self.root / ".ergon/config.toml"
        cfg.write_text(cfg.read_text().replace('runtime = "true"', f'runtime = {json.dumps(sys.executable + " lint.py")}'))
        sh("git", "commit", "-qam", "runtime lint", cwd=self.root)
        self.env["FAKE_WEAKEN"] = "rules.txt|eval("
        out = self.ergon("dispatch").stdout
        self.assertEqual(self.status("T-001"), "done", out)
        self.assertEqual(self.rows()[0]["layer"], "runtime")
        self.ergon("new", "task", "Bad layer", "--tier", "haiku")
        t2 = self.task_file("T-002")
        t2.write_text(re.sub(r"^touches:.*$", "touches: []\nharden: [../x]\nharden_layer: unit", t2.read_text(),
                             count=1, flags=re.M))
        r = self.ergon("check", check=False)
        self.assertIn("harden: '../x' isn't an incident id", r.stdout)
        self.assertIn("harden_layer: 'unit' isn't one of static, runtime", r.stdout)


class TestProveUnits(unittest.TestCase):
    def test_test_file_patterns(self):
        from ergon import config as cfg, prove as disp
        old = cfg.TESTS
        try:
            cfg.TESTS = ["tests/**", "**/*_test.go", "spec", "test_*.py"]
            for path in ("tests/a.sh", "tests/x/y.py", "x_test.go", "pkg/a/x_test.go", "spec/a.rb", "src/spec/b.rb",
                         "test_app.py", "src/test_app.py"):
                self.assertTrue(disp.test_file_hit(path), path)
            for path in ("app.py", "x_test.go.orig", "src/tests/a.sh", "pkg/test.go", "specs/a.rb"):
                self.assertFalse(disp.test_file_hit(path), path)
        finally:
            cfg.TESTS = old


class TestProve(KilledGate, DispatchProject):
    """The red-on-base proof (T-102): a branch that adds or changes a test file must make the runtime
    gate go red on its base with only its test files overlaid. The toy suite runs tests/*.sh, each a
    line of shell checking app.txt, and lists tests/ first so the proof's log shows the overlay."""
    config = DispatchProject.config.replace('worker_rules = ".ergon/WORKER.md"', 'worker_rules = ".ergon/WORKER.md"\n'
                                            '        verify_rounds = 1')
    RUNTIME = 'ls tests; for f in tests/*.sh; do sh "$f" || exit 1; done'

    def setUp(self):
        super().setUp()
        (self.root / "app.txt").write_text("old\n")
        (self.root / "tests").mkdir()
        (self.root / "tests" / "t_base.sh").write_text("true\n")
        (self.root / "legacy.txt").write_text("kept\n")
        (self.root / "tests" / "t_old.sh").write_text("grep -q kept legacy.txt\n")
        self.gates()
        sh("git", "add", "-A", cwd=self.root)
        sh("git", "commit", "-qm", "toy suite", cwd=self.root)
        self.seen = Path(self.tmp.name) / "seen.jsonl"
        home = Path(self.tmp.name) / "home"
        home.mkdir()
        self.env.update(FAKE_SEEN=str(self.seen), HOME=str(home), FAKE_TRANSCRIPT_AGE="0",
                        FAKE_FIX_RESULT="tried\nRESULT: done")
        self.env.pop("CLAUDE_CONFIG_DIR", None)

    def gates(self, extra=""):
        cfg = self.root / ".ergon/config.toml"
        text = re.sub(r"\n\[gates\].*", "", cfg.read_text(), flags=re.S)
        cfg.write_text(text + f"\n[gates]\nruntime = {json.dumps(self.RUNTIME)}\ntests = [\"tests/**\"]\n{extra}")

    def task(self, tier="easy", extra=""):
        self.ergon("new", "task", "Change the app", "--tier", tier)
        p = self.task_file("T-001")
        if extra:
            p.write_text(re.sub(r"^touches:.*$", lambda m: m[0] + "\n" + extra, p.read_text(), count=1, flags=re.M))
        stamp(p)

    def rows(self, event="prove"):
        return [r for r in history(self.root) if r["task"] == "T-001" and r["event"] == event]

    def calls(self):
        return [json.loads(l) for l in self.seen.read_text().splitlines()] if self.seen.exists() else []

    def notes(self):
        return self.task_file("T-001").read_text().split("## Notes", 1)[1]

    def scratch_gone(self):
        self.assertNotIn("T-001-prove", sh("git", "worktree", "list", cwd=self.root).stdout)
        self.assertFalse((self.root / ".ergon" / "worktrees" / "T-001-prove").exists())

    def base_run(self, row):
        """What the runtime gate printed on the base with the overlay: its section of the proof's log."""
        return (self.root / row["log"]).read_text().split("===== base + the branch's test files", 1)[1]

    def slow_on_base(self, branch):
        """The runtime gate runs `branch` where app.txt has the worker's line, and hangs on the base."""
        self.RUNTIME = f"if grep -q new app.txt; then {branch}; else {self.hang}; fi"
        self.gates()
        sh("git", "commit", "-qam", "slow gate", cwd=self.root)
        self.task()

    def test_a_killed_proof_is_not_red_on_the_base(self):  # T-901
        self.slow_on_base("true")
        self.env["FAKE_WRITES"] = "app.txt|new;tests/t_app.sh|grep -q new app.txt"
        self.assert_no_verdict(self.interrupted("dispatch"), True)
        self.scratch_gone()

    def test_a_killed_rerun_on_the_base_files_no_task(self):  # T-901
        self.slow_on_base("exit 1")
        self.env.update(FAKE_WRITES="app.txt|new", FAKE_FIX_RESULT="RESULT: blocked — outside: trunk is broken")
        out = self.interrupted("dispatch")
        rows = [r for r in history(self.root) if r["task"] == "T-001"]
        self.assertEqual([r["ok"] for r in rows if r["event"] == "verify"], [False, False], out)  # the real reds
        (block,) = [r for r in rows if r["event"] == "blocked"]
        self.assertTrue(block["reason"].startswith("killed by a second Ctrl-C"), block)
        self.assertIs(block["asked"], False)
        self.assertFalse(list((self.root / ".ergon/tasks" / "items").glob("T-002*")), out)

    def test_new_test_red_on_base_lands(self):
        self.task()
        self.env["FAKE_WRITES"] = "app.txt|new;tests/t_old.sh|grep -q new app.txt;tests/t_app.sh|grep -q new app.txt"
        out = self.ergon("dispatch").stdout
        self.assertEqual(self.status("T-001"), "done", out)
        self.assertIn("prove    T-001  red on the base", out)
        [row] = self.rows()
        self.assertIs(row["ok"], True)
        self.assertEqual(sorted(row["files"]), ["tests/t_app.sh", "tests/t_old.sh"])
        self.assertEqual(row["exit"], 1)
        self.assertNotIn("round", row)
        self.assertIsInstance(row["seconds"], (int, float))
        self.assertIn("exit 1", self.base_run(row))
        self.assertIn("it must go red", self.calls()[0]["prompt"])  # the worker is told up front
        self.scratch_gone()
        # its order: the gates go green on the branch, then the proof
        events = [r["event"] for r in history(self.root) if r["task"] == "T-001" and r["event"] in ("verify", "prove")]
        self.assertEqual(events, ["verify", "prove"])

    def test_weak_test_gets_a_fix_round_then_blocks(self):
        self.task()
        self.env["FAKE_WRITES"] = "app.txt|new;tests/t_app.sh|grep -q . app.txt"
        out = self.ergon("dispatch").stdout
        self.assertEqual(self.status("T-001"), "blocked", out)
        self.assertEqual([(r["ok"], r.get("round")) for r in self.rows()], [(False, None), (False, 2)])
        calls = self.calls()
        self.assertEqual(len(calls), 2)
        self.assertIn("red-on-base proof failed", calls[1]["prompt"])
        self.assertIn("tests/t_app.sh", calls[1]["prompt"])
        self.assertIn("RESULT: blocked — outside:", calls[1]["prompt"])
        notes = self.notes()
        self.assertIn("red-on-base proof", notes)
        self.assertIn("pass without its change", notes)
        self.assertIn("no verify fix rounds left", notes)
        [fix] = [r for r in self.rows("worker_end") if r.get("after")]
        self.assertEqual((fix["after"], fix["round"]), ("prove", 2))
        self.scratch_gone()
        stats = self.ergon("stats").stdout
        self.assertIn("red-on-base proof", stats)
        self.assertIn("runs 2  red (proved) 0  green on the base 2  waived 0", stats)
        self.assertIn("fix rounds it sent back 1: 5h <1%, 7d <1%", stats)
        self.assertRegex(stats, r"time \d+\.\d+s \(mean \d+\.\d+s a run\)")
        pyramid = stats.split("trust pyramid", 1)[1]
        self.assertIn("prove", pyramid)

    def test_fix_round_that_makes_a_test_fail_on_the_base_lands(self):
        self.task()
        self.env.update(FAKE_WRITES="app.txt|new;tests/t_app.sh|true", FAKE_PROVE_FIX="tests/t_app.sh|grep -q new app.txt")
        out = self.ergon("dispatch").stdout
        self.assertEqual(self.status("T-001"), "done", out)
        self.assertEqual([r["ok"] for r in self.rows()], [False, True])
        self.assertIn("verify passed after 1 fix round(s)", self.notes())
        self.scratch_gone()

    def test_outside_waives_the_proof_and_notes_say_why(self):
        self.task()
        self.env.update(FAKE_WRITES="app.txt|new;tests/t_app.sh|true",
                        FAKE_FIX_RESULT="RESULT: blocked — outside: a pure refactor, no behaviour to pin")
        out = self.ergon("dispatch").stdout
        self.assertEqual(self.status("T-001"), "done", out)
        self.assertEqual([(r["ok"], r.get("waived")) for r in self.rows()],
                         [(False, None), (None, "outside: a pure refactor, no behaviour to pin")])
        self.assertIn("red-on-base proof waived by the worker: outside: a pure refactor", self.notes())
        self.assertEqual(len([r for r in history(self.root) if r["task"] == "T-001" and r["event"] == "created"]), 1)
        self.assertIn("waived 1", self.ergon("stats").stdout)
        self.scratch_gone()

    def test_no_test_changes_skips_the_proof(self):
        self.task()
        self.env["FAKE_WRITES"] = "app.txt|old too"  # tests stay as they are
        out = self.ergon("dispatch").stdout
        self.assertEqual(self.status("T-001"), "done", out)
        self.assertEqual(self.rows(), [])
        self.assertNotIn("red-on-base proof", self.ergon("stats").stdout)
        self.scratch_gone()

    def test_test_only_branch_skips_the_proof_and_history_says_why(self):
        """Every changed path is a test file (here an edit and a deletion), so base + overlay is the
        tip's tree and the proof could only go green: it is skipped, with no fix round."""
        cfg = self.root / ".ergon/config.toml"  # the fake worker also commits T-001.txt: count it as a test file
        cfg.write_text(cfg.read_text().replace('tests = ["tests/**"]', 'tests = ["tests/**", "T-001.txt"]'))
        sh("git", "commit", "-qam", "T-001.txt is a test file", cwd=self.root)
        self.task()
        self.env["FAKE_WRITES"] = "tests/t_base.sh|true # fixture fix;tests/t_old.sh|-"
        out = self.ergon("dispatch").stdout
        self.assertEqual(self.status("T-001"), "done", out)
        self.assertEqual([(r["ok"], r.get("waived"), r.get("round")) for r in self.rows()],
                         [(None, "skipped: the branch changes only test files", None)])
        self.assertEqual([r for r in self.rows("worker_end") if r.get("after")], [])  # no fix round
        self.assertIn("runs 0  red (proved) 0  green on the base 0  waived 1", self.ergon("stats").stdout)
        self.scratch_gone()

    def test_deleting_tests_alone_proves_nothing(self):
        self.task()
        self.env["FAKE_WRITES"] = "app.txt|new;tests/t_old.sh|-"
        out = self.ergon("dispatch").stdout
        self.assertEqual(self.status("T-001"), "done", out)
        self.assertEqual(self.rows(), [])

    def test_rename_overlays_the_deletion_and_the_addition(self):
        """A renamed test is its old path deleted and its new one added: on the base the old test is
        gone (or its own pass would hide nothing, and its name could clash) and the new one runs."""
        self.task()
        self.env["FAKE_WRITES"] = "app.txt|new;tests/t_old.sh|-;tests/t_renamed.sh|grep -q new app.txt"
        out = self.ergon("dispatch").stdout
        self.assertEqual(self.status("T-001"), "done", out)
        [row] = self.rows()
        self.assertEqual(sorted(row["files"]), ["tests/t_old.sh", "tests/t_renamed.sh"])
        seen = self.base_run(row)
        self.assertIn("t_renamed.sh", seen)
        self.assertIn("t_base.sh", seen)
        self.assertNotIn("t_old.sh", seen)

    def test_task_prove_no_opts_out(self):
        self.task(extra="prove: no")
        self.env["FAKE_WRITES"] = "app.txt|new;tests/t_app.sh|true"
        self.assertNotIn("red-on-base proof", self.ergon("dispatch", "--dry-run").stdout)
        out = self.ergon("dispatch").stdout
        self.assertEqual(self.status("T-001"), "done", out)
        self.assertEqual(self.rows(), [])
        self.assertNotIn("it must go red", self.calls()[0]["prompt"])

    def test_prove_tiers_opts_a_tier_out(self):
        self.gates('prove_tiers = ["opus"]\n')
        sh("git", "commit", "-qam", "hard only", cwd=self.root)
        self.task(tier="easy")
        self.env["FAKE_WRITES"] = "app.txt|new;tests/t_app.sh|true"
        self.assertNotIn("red-on-base proof", self.ergon("dispatch", "--dry-run").stdout)
        out = self.ergon("dispatch").stdout
        self.assertEqual(self.status("T-001"), "done", out)
        self.assertEqual(self.rows(), [])

    def test_dry_run_names_the_proof(self):
        self.task()
        self.assertIn("red-on-base proof if it changes tests/**", self.ergon("dispatch", "--dry-run").stdout)

    def test_bad_prove_tiers_is_a_config_error(self):
        self.gates('prove_tiers = ["human"]\n')
        r = self.ergon("board", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("prove_tiers", r.stderr + r.stdout)


class TestProveReviewed(TestProve):
    """TestProve's toy suite with the reviewer on: it hears about a waived proof."""
    config = TestProve.config.replace('verify_rounds = 1', 'verify_rounds = 1\n        review = ["sonnet", "haiku"]')

    def test_review_prompt_quotes_the_waiver_reason(self):
        self.task()
        self.env.update(FAKE_WRITES="app.txt|new;tests/t_app.sh|true",
                        FAKE_FIX_RESULT="RESULT: blocked — outside: a pure refactor, no behaviour to pin")
        out = self.ergon("dispatch").stdout
        self.assertEqual(self.status("T-001"), "done", out)
        prompt = [c["prompt"] for c in map(json.loads, self.seen.read_text().splitlines()) if c["agent"] == "REVIEW"]
        self.assertTrue(prompt, "no review ran")
        self.assertIn("waived the red-on-base proof", prompt[-1])
        self.assertIn("outside: a pure refactor, no behaviour to pin", prompt[-1])

    def test_review_prompt_has_no_waiver_section_without_one(self):
        self.task()
        self.env["FAKE_WRITES"] = "app.txt|old too"
        self.ergon("dispatch")
        prompt = [c["prompt"] for c in map(json.loads, self.seen.read_text().splitlines()) if c["agent"] == "REVIEW"]
        self.assertTrue(prompt, "no review ran")
        self.assertNotIn("waived the red-on-base proof", prompt[-1])


class TestGateWeakeningFields(Project):
    """A task's `verify:` replaces the runtime gate and `prove: no` skips the red-on-base proof, so
    `set` won't write them and both are in the brief digest (T-138)."""

    def test_set_refuses_verify_and_prove_no(self):
        self.ergon("new", "task", "X", "--tier", "sonnet")
        stamp(self.task_file("T-001"))
        before = self.task_file("T-001").read_text()
        for env in (None, clean_env(CLAUDECODE="1")):
            for kv in ("verify=true", "verify=pytest -x", "verify=", "prove=no", "prove=False", "prove=0"):
                r = self.ergon("set", "T-001", kv, check=False, env=env)
                self.assertNotEqual(r.returncode, 0, kv)
                self.assertIn("set won't write it", r.stderr, kv)
                r = self.ergon("set", "T-001", "tier=hard", kv, check=False, env=env)  # nothing of a refused set lands
                self.assertNotEqual(r.returncode, 0, kv)
        self.assertEqual(self.task_file("T-001").read_text(), before)
        self.ergon("set", "T-001", "prove=yes")  # turning the proof on weakens nothing
        self.assertIn("prove: yes\n", self.task_file("T-001").read_text())

    def test_set_cant_smuggle_a_field_past_its_refusal(self):
        """The file reads keys stripped and splits on the first `:` and on line breaks, so set
        refuses whatever it would write that reads back as another field."""
        self.ergon("new", "task", "X", "--tier", "sonnet")
        before = self.task_file("T-001").read_text()
        for kv in ("verify =true", " prove=no", "verify:x=true", "tier=hard\nverify: true",
                   "tier=hard\rprove: no", "approved =Me", "x y=1", "=1"):
            r = self.ergon("set", "T-001", kv, check=False)
            self.assertNotEqual(r.returncode, 0, kv)
        self.assertEqual(self.task_file("T-001").read_text(), before)
        self.ergon("set", "T-001", " tier =hard")  # a padded key that isn't refused lands under its real name
        self.assertIn("\ntier: hard\n", self.task_file("T-001").read_text())

    def test_digest_covers_verify_and_prove_no(self):
        from ergon.tasks import brief_digest
        t = {"id": "T-1", "title": "x", "tier": "medium", "touches": ["a"], "_body": "## What\n\nx\n"}
        base = brief_digest(t)
        for extra in ({"verify": ""}, {"prove": ""}, {"prove": "yes"}):  # unset or on: the old digest stands
            self.assertEqual(brief_digest({**t, **extra}), base, extra)
        weak = [brief_digest({**t, **extra}) for extra in ({"verify": "true"}, {"verify": "pytest -x"}, {"prove": "no"})]
        self.assertNotIn(base, weak)
        self.assertEqual(len(set(weak)), 3)
        for no in ("No", " false ", "0"):
            self.assertEqual(brief_digest({**t, "prove": no}), weak[2], no)
        self.assertEqual(brief_digest({**t, "verify": " pytest   -x "}), weak[1])

    def test_hand_edit_on_an_approved_task_changes_its_digest(self):
        from ergon.tasks import brief_digest, parse
        self.ergon("new", "task", "X", "--tier", "sonnet")
        f = self.task_file("T-001")
        stamp(f)
        base = brief_digest(parse(f))
        for line in ("verify: true\n", "prove: no\n"):
            text = f.read_text()
            f.write_text(text.replace("\n---\n", f"\n{line}---\n", 1))
            self.assertNotEqual(brief_digest(parse(f)), base, line)
            f.write_text(text)
        self.assertEqual(brief_digest(parse(f)), base)

    def test_guard_refuses_writing_verify(self):
        """Local mode has no digest to catch it, so the guard refuses an agent's edit that adds,
        changes or removes a task's `verify:`, by Edit, MultiEdit or Write (T-150)."""
        self.ergon("new", "task", "X", "--tier", "sonnet")
        f = self.task_file("T-001")
        stamp(f)
        add = f.read_text().replace("\n---\n", "\nverify: true\n---\n", 1)
        refused = "`verify:` overrides the runtime gate"
        for tool, inp in (("Edit", {"old_string": "tier: medium", "new_string": "tier: medium\nverify: true"}),
                          ("Edit", {"old_string": "tier_why:", "new_string": "verify: true  # ok\ntier_why:"}),
                          ("MultiEdit", {"edits": [{"old_string": "## What", "new_string": "## What\nx"},
                                                   {"old_string": "tier: medium", "new_string": "tier: medium\n verify : true"}]}),
                          ("Write", {"content": add})):
            self.assertIn(refused, self.guard(tool, {"file_path": str(f), **inp}) or "", (tool, inp))
        f.write_text(add)  # a human wrote one: changing or removing it is a human's edit too
        for new in ("verify: pytest -x", "verify:", ""):
            why = self.guard("Edit", {"file_path": str(f), "old_string": "verify: true", "new_string": new})
            self.assertIn(refused, why or "", new)
        self.assertIsNone(self.guard("Edit", {"file_path": str(f), "old_string": "## What", "new_string": "## What\nx"}))
        # a `verify:` line in the body isn't frontmatter
        self.assertIsNone(self.guard("Edit", {"file_path": str(f), "old_string": "## Notes",
                                              "new_string": "## Notes\nverify: true"}))
        # a new task file that brings its own gate is refused too; one without passes
        new = str(f.with_name("T-009-new.md"))
        fresh = "---\nid: T-009\ntitle: New\ntier: medium\nstatus: proposed\napproved:\n---\n\n## What\nx\n"
        self.assertIsNone(self.guard("Write", {"file_path": new, "content": fresh}))
        why = self.guard("Write", {"file_path": new, "content": fresh.replace("approved:", "approved:\nverify: true")})
        self.assertIn(refused, why or "")

    def test_guard_refuses_setting_prove_no(self):
        """As with `verify:`, the guard refuses an agent's edit that turns the red-on-base proof
        off, whatever spelling of no it uses (T-150)."""
        self.ergon("new", "task", "X", "--tier", "sonnet")
        f = self.task_file("T-001")
        stamp(f)
        refused = "`prove: no` skips the red-on-base proof"
        for no in ("no", " No", " false", " 0", " no  # mechanical"):
            why = self.guard("Edit", {"file_path": str(f), "old_string": "tier: medium",
                                      "new_string": f"tier: medium\nprove:{no}"})
            self.assertIn(refused, why or "", no)
        why = self.guard("Write", {"file_path": str(f), "content": f.read_text().replace("\n---\n", "\nprove: no\n---\n", 1)})
        self.assertIn(refused, why or "")
        f.write_text(f.read_text().replace("\n---\n", "\nprove: yes\n---\n", 1))
        why = self.guard("Edit", {"file_path": str(f), "old_string": "prove: yes", "new_string": "prove: false"})
        self.assertIn(refused, why or "")
        # turning the proof on, or taking `prove: no` off, weakens nothing
        f.write_text(f.read_text().replace("prove: yes", "prove: no"))
        for new in ("prove: yes", "", "prove: false"):
            self.assertIsNone(self.guard("Edit", {"file_path": str(f), "old_string": "prove: no", "new_string": new}), new)

    def test_guard_refuses_writing_harden_fields(self):
        """`set` refuses `harden=` and `harden_layer=` (T-149); the guard refuses the same edit by
        hand, adding, changing or removing either, by Edit, MultiEdit or Write (T-153)."""
        self.ergon("new", "task", "X", "--tier", "sonnet")
        f = self.task_file("T-001")
        stamp(f)
        plain = f.read_text()
        for key, val, other in (("harden", "[I-1]", "[I-1, I-2]"), ("harden_layer", "unit", "static")):
            refused = f"`{key}:` decides what a harden task must prove"
            line = f"{key}: {val}"
            add = plain.replace("\n---\n", f"\n{line}\n---\n", 1)
            for tool, inp in (("Edit", {"old_string": "tier: medium", "new_string": f"tier: medium\n{line}"}),
                              ("Edit", {"old_string": "tier_why:", "new_string": f" {key} :{val}  # ok\ntier_why:"}),
                              ("MultiEdit", {"edits": [{"old_string": "## What", "new_string": "## What\nx"},
                                                       {"old_string": "tier: medium", "new_string": f"tier: medium\n{line}"}]}),
                              ("Write", {"content": add})):
                self.assertIn(refused, self.guard(tool, {"file_path": str(f), **inp}) or "", (tool, inp))
            f.write_text(add)  # a human wrote one: changing or removing it is a human's edit too
            for new in (f"{key}: {other}", f"{key}:", ""):
                why = self.guard("Edit", {"file_path": str(f), "old_string": line, "new_string": new})
                self.assertIn(refused, why or "", new)
            why = self.guard("Write", {"file_path": str(f), "content": plain})
            self.assertIn(refused, why or "")
            # other edits to a harden task pass, and so does a harden line in the body
            self.assertIsNone(self.guard("Edit", {"file_path": str(f), "old_string": "## What", "new_string": "## What\nx"}))
            self.assertIsNone(self.guard("Edit", {"file_path": str(f), "old_string": "## Notes",
                                                  "new_string": f"## Notes\n{key}: {other}"}))
            f.write_text(plain)
        # a new task file that arrives as a harden task is refused too
        new = str(f.with_name("T-009-new.md"))
        fresh = "---\nid: T-009\ntitle: New\ntier: medium\nstatus: proposed\napproved:\n---\n\n## What\nx\n"
        self.assertIsNone(self.guard("Write", {"file_path": new, "content": fresh}))
        for line in ("harden: [I-1]", "harden_layer: unit"):
            why = self.guard("Write", {"file_path": new, "content": fresh.replace("approved:", f"approved:\n{line}")})
            self.assertIn("decides what a harden task must prove", why or "", line)


class TestGateWeakeningFieldsSigned(unittest.TestCase):
    """Shared mode: `verify:` or `prove: no` written into an approved task after its signed approval
    un-approves it, as any brief edit does (T-138). Borrows test_shared's signed-approval fixture,
    imported here since test_shared imports this module."""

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

    def test_weakening_an_approved_task_unapproves_it(self):
        self.start()
        self.ergon(self.a, "approve", "T-001", inp="y\n")
        self.counts(self.a, "T-001")
        for line in ("verify: true\n", "prove: no\n"):
            f = self.task(self.a, "T-001")
            text = f.read_text()
            f.write_text(text.replace("\n---\n", f"\n{line}---\n", 1))
            self.doesnt_count(self.a, "T-001", "brief changed after approval")
            f.write_text(text)
            self.counts(self.a, "T-001")


class TestHardenInDigest(Project):
    """A harden task's `harden:` and `harden_layer:` are in the brief digest, so changing either
    after approval un-approves it (T-134)."""

    I1, I2 = "T-001-20261101-120000", "T-002-20261102-120000"

    def test_digest_covers_harden_and_its_layer(self):
        from ergon.tasks import brief_digest
        t = {"id": "T-1", "title": "x", "tier": "medium", "touches": ["a"], "_body": "## What\n\nx\n"}
        base = brief_digest(t)
        for extra in ({"harden": []}, {"harden": ""}, {"harden_layer": "runtime"}):  # no incidents: the old digest stands
            self.assertEqual(brief_digest({**t, **extra}), base, extra)
        one = brief_digest({**t, "harden": [self.I1]})
        two = brief_digest({**t, "harden": [self.I1, self.I2]})
        rt = brief_digest({**t, "harden": [self.I1], "harden_layer": "runtime"})
        self.assertEqual(len({base, one, two, rt}), 4)
        self.assertEqual(brief_digest({**t, "harden": [self.I1], "harden_layer": "static"}), one)  # the default, spelt out
        self.assertEqual(brief_digest({**t, "harden": [self.I2, self.I1, self.I1]}), two)  # a set: order and repeats don't count
        self.assertEqual(brief_digest({**t, "harden": f"{self.I1}, {self.I2}"}), two)

    def test_hand_edit_on_an_approved_task_changes_its_digest(self):
        from ergon.tasks import brief_digest, parse
        self.ergon("new", "task", "X", "--tier", "sonnet")
        f = self.task_file("T-001")
        f.write_text(f.read_text().replace("\n---\n", f"\nharden: [{self.I1}]\n---\n", 1))
        stamp(f)
        self.ergon("check")
        base = brief_digest(parse(f))
        for old, new in ((f"harden: [{self.I1}]", f"harden: [{self.I1}, {self.I2}]"),
                         (f"harden: [{self.I1}]", f"harden: [{self.I2}]"),
                         (f"harden: [{self.I1}]\n", f"harden: [{self.I1}]\nharden_layer: runtime\n")):
            text = f.read_text()
            f.write_text(text.replace(old, new, 1))
            self.assertNotEqual(brief_digest(parse(f)), base, new)
            f.write_text(text)
        self.assertEqual(brief_digest(parse(f)), base)

    def test_set_refuses_harden_and_its_layer(self):
        """A harden task skips the red-on-base proof and `harden_layer:` picks the gate its own proof
        runs, so set won't write either, not even to clear one (T-149)."""
        from ergon.tasks import brief_digest, parse
        self.ergon("new", "task", "X", "--tier", "sonnet")
        f = self.task_file("T-001")
        stamp(f)
        plain = f.read_text()
        for env in (None, clean_env(CLAUDECODE="1")):
            for kv in (f"harden={self.I1}", f"harden=[{self.I1}]", "harden=", "harden_layer=runtime",
                       "harden_layer=static", "harden_layer=", " harden =x", "harden_layer =runtime"):
                r = self.ergon("set", "T-001", kv, check=False, env=env)
                self.assertNotEqual(r.returncode, 0, kv)
                self.assertIn("set won't write it", r.stderr, kv)
                r = self.ergon("set", "T-001", "tier=hard", kv, check=False, env=env)  # nothing of a refused set lands
                self.assertNotEqual(r.returncode, 0, kv)
        self.assertEqual(f.read_text(), plain)
        f.write_text(plain.replace("\n---\n", f"\nharden: [{self.I1}]\n---\n", 1))  # a harden task can't be loosened
        hard = f.read_text()
        base = brief_digest(parse(f))
        for kv in ("harden=", f"harden={self.I2}", "harden_layer=runtime"):
            self.assertNotEqual(self.ergon("set", "T-001", kv, check=False).returncode, 0, kv)
        self.assertEqual(f.read_text(), hard)
        self.assertEqual(brief_digest(parse(f)), base)


class TestSuppressOk(Project):
    """`suppress_ok:` names the files a task may add a suppression marker to (T-160): it is in the
    brief digest, `set` refuses it, and the guard refuses an agent's edit to it."""

    def test_digest_covers_suppress_ok(self):
        from ergon.tasks import brief_digest
        t = {"id": "T-1", "title": "x", "tier": "medium", "touches": ["a"], "_body": "## What\n\nx\n"}
        base = brief_digest(t)
        for none in ([], "", "[]"):  # no files: the old digest stands
            self.assertEqual(brief_digest({**t, "suppress_ok": none}), base, none)
        one = brief_digest({**t, "suppress_ok": ["a.py"]})
        two = brief_digest({**t, "suppress_ok": ["a.py", "b.py"]})
        self.assertEqual(len({base, one, two}), 3)
        self.assertEqual(brief_digest({**t, "suppress_ok": ["b.py", "a.py", "a.py/"]}), two)  # a set
        self.assertEqual(brief_digest({**t, "suppress_ok": "a.py, b.py"}), two)

    def test_set_refuses_suppress_ok(self):
        self.ergon("new", "task", "X", "--tier", "sonnet")
        f = self.task_file("T-001")
        stamp(f)
        plain = f.read_text()
        for env in (None, clean_env(CLAUDECODE="1")):
            for kv in ("suppress_ok=a.py", "suppress_ok=[a.py]", "suppress_ok=", " suppress_ok =a.py"):
                r = self.ergon("set", "T-001", kv, check=False, env=env)
                self.assertNotEqual(r.returncode, 0, kv)
                self.assertIn("`suppress_ok:` names the files", r.stderr, kv)
                self.assertIn("set won't write it", r.stderr, kv)
                r = self.ergon("set", "T-001", "tier=hard", kv, check=False, env=env)  # nothing of a refused set lands
                self.assertNotEqual(r.returncode, 0, kv)
        self.assertEqual(f.read_text(), plain)

    def test_guard_refuses_writing_suppress_ok(self):
        self.ergon("new", "task", "X", "--tier", "sonnet")
        f = self.task_file("T-001")
        stamp(f)
        plain = f.read_text()
        refused = "`suppress_ok:` names the files the weakening check lets a task add a suppression marker to"
        line = "suppress_ok: [a.py]"
        add = plain.replace("\n---\n", f"\n{line}\n---\n", 1)
        for tool, inp in (("Edit", {"old_string": "tier: medium", "new_string": f"tier: medium\n{line}"}),
                          ("Edit", {"old_string": "tier_why:", "new_string": " suppress_ok :a.py  # ok\ntier_why:"}),
                          ("MultiEdit", {"edits": [{"old_string": "## What", "new_string": "## What\nx"},
                                                   {"old_string": "tier: medium", "new_string": f"tier: medium\n{line}"}]}),
                          ("Write", {"content": add})):
            self.assertIn(refused, self.guard(tool, {"file_path": str(f), **inp}) or "", (tool, inp))
        f.write_text(add)  # a human wrote one: changing or removing it is a human's edit too
        for new in ("suppress_ok: [a.py, b.py]", "suppress_ok: [b.py]", "suppress_ok:", ""):
            why = self.guard("Edit", {"file_path": str(f), "old_string": line, "new_string": new})
            self.assertIn(refused, why or "", new)
        self.assertIn(refused, self.guard("Write", {"file_path": str(f), "content": plain}) or "")
        # re-spacing the same list, other edits, and a suppress_ok line in the body pass
        self.assertIsNone(self.guard("Edit", {"file_path": str(f), "old_string": line, "new_string": "suppress_ok: [ a.py ]"}))
        self.assertIsNone(self.guard("Edit", {"file_path": str(f), "old_string": "## What", "new_string": "## What\nx"}))
        self.assertIsNone(self.guard("Edit", {"file_path": str(f), "old_string": "## Notes",
                                              "new_string": "## Notes\nsuppress_ok: [b.py]"}))
        # a new task file that arrives with one is refused too
        new = str(f.with_name("T-009-new.md"))
        fresh = "---\nid: T-009\ntitle: New\ntier: medium\nstatus: proposed\napproved:\n---\n\n## What\nx\n"
        self.assertIsNone(self.guard("Write", {"file_path": new, "content": fresh}))
        why = self.guard("Write", {"file_path": new, "content": fresh.replace("approved:", f"approved:\n{line}")})
        self.assertIn(refused, why or "")

    def test_check_refuses_a_glob(self):
        self.ergon("new", "task", "X", "--tier", "sonnet")
        f = self.task_file("T-001")
        f.write_text(f.read_text().replace("\n---\n", "\nsuppress_ok: [a.py, src/*.py]\n---\n", 1))
        r = self.ergon("check", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("suppress_ok: 'src/*.py' is a glob", r.stdout + r.stderr)
        f.write_text(f.read_text().replace(", src/*.py", ""))
        self.ergon("check")


class TestHardenInDigestSigned(unittest.TestCase):
    """Shared mode: changing an approved harden task's `harden:` or `harden_layer:` after its signed
    approval un-approves it (T-134). Borrows test_shared's fixture, as TestGateWeakeningFieldsSigned does."""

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

    def test_changing_an_approved_harden_task_unapproves_it(self):
        i1, i2 = TestHardenInDigest.I1, TestHardenInDigest.I2
        self.start()
        self.edit(self.a, "T-001", "\n---\n", f"\nharden: [{i1}]\n---\n")
        self.ergon(self.a, "approve", "T-001", inp="y\n")
        self.counts(self.a, "T-001")
        for old, new in ((f"harden: [{i1}]", f"harden: [{i1}, {i2}]"),
                         (f"harden: [{i1}]\n", f"harden: [{i1}]\nharden_layer: runtime\n")):
            f = self.task(self.a, "T-001")
            text = f.read_text()
            self.edit(self.a, "T-001", old, new)
            self.doesnt_count(self.a, "T-001", "brief changed after approval")
            f.write_text(text)
            self.counts(self.a, "T-001")


class TestSignedLocal(DispatchProject):
    """[signing] in local mode (T-210): approve signs `<ID> sha256:<digest>` with ssh-keygen into
    <state>/approvals/, and a task or epic counts as approved only if a signature from a key in the
    approvers file, as committed on the trunk, covers its brief as it is now. Each failing case is
    left out by `next`, reported by `check` and skipped by dispatch."""
    config = DispatchProject.config + '''
        [signing]
        approvers = ".ergon/approvers"
    '''

    def setUp(self):
        super().setUp()
        self.env["ERGON_ASK_STDIN"] = "1"
        self.keys = Path(self.tmp.name) / "keys"
        self.keys.mkdir()
        for name in ("a", "x"):  # a is listed, x isn't
            sh("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"{name}@example.com",
               "-f", str(self.keys / name), cwd=self.keys)
        self.approvers = self.root / ".ergon" / "approvers"
        self.approvers.write_text(self.line("a"))
        sh("git", "add", "-A", cwd=self.root)
        sh("git", "commit", "-qm", "approvers", cwd=self.root)
        sh("git", "config", "user.signingkey", str(self.keys / "a.pub"), cwd=self.root)
        self.ergon("new", "task", "One", "--tier", "haiku")

    def line(self, key):
        return f'{key}@example.com namespaces="ergon" {(self.keys / (key + ".pub")).read_text().strip()}\n'

    def approve(self, *ids, check=True):
        return self.ergon("approve", *ids, inp="y\n", check=check)

    def digest(self, tid):
        from ergon import tasks as T
        return T.brief_digest(T.parse(self.task_file(tid)))

    def counts(self, tid, run=False):
        """next lists tid, check passes, and dispatch would run it (or, with run, runs it)."""
        self.assertIn(f"  {tid}  ", self.ergon("next").stdout)
        r = self.ergon("check", check=False)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"would run  {tid}", self.ergon("dispatch", "--dry-run").stdout)
        if run:
            out = self.ergon("dispatch", "--ids", tid).stdout
            self.assertEqual(self.status(tid), "done", out)

    def doesnt_count(self, tid, why, what="ready"):
        """next leaves tid out, check reports it with `why`, dispatch neither plans nor launches it."""
        r = self.ergon("next")
        self.assertNotIn(f"  {tid}  ", r.stdout)
        self.assertIn(f"left out because their approval doesn't verify: {tid}", r.stdout)
        r = self.ergon("check", check=False)
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn(f"{tid}: {what}, but its approval doesn't verify: {why}", r.stdout)
        r = self.ergon("dispatch", "--dry-run")
        self.assertNotIn(f"would run  {tid}", r.stdout)
        self.assertIn(f"skipped  {tid}  approval doesn't verify: {why}", r.stdout)
        r = self.ergon("dispatch", "--ids", tid)
        self.assertEqual(self.status(tid), what, r.stdout)
        self.assertFalse((self.root / tid / "").exists() or (self.root / f"{tid}.txt").exists(), r.stdout)

    def sign_by_hand(self, tid, key):
        """A stamp plus an approval file signed with `key` over tid's current brief: what approve
        would write, made without it."""
        stamp(self.task_file(tid))
        folder = self.root / ".ergon/tasks" / "approvals"
        folder.mkdir(exist_ok=True)
        msg = folder / "2099-01-01-000000-1-0.txt"
        msg.write_text(f"{tid} sha256:{self.digest(tid)} category:feature\n")
        sh("ssh-keygen", "-Y", "sign", "-n", "ergon", "-f", str(self.keys / key), str(msg), cwd=folder)

    def test_order_needs_no_signing_key_and_check_stays_clean(self):
        """T-775: `order:` is outside the brief digest, so ordering approved tasks asks for no key and
        never un-approves them."""
        self.ergon("new", "task", "Two", "--tier", "haiku")
        self.approve("T-001", "T-002")
        sh("git", "config", "--unset", "user.signingkey", cwd=self.root)
        before = self.digest("T-001")
        r = self.ergon("order", "T-002", "T-001")
        self.assertIn("T-002: order", r.stdout)
        self.assertEqual(self.digest("T-001"), before)
        self.assertEqual(self.ergon("check", check=False).returncode, 0)
        self.counts("T-001")

    def test_ratifying_a_done_task_is_signed_like_any_approval(self):
        """T-452: a done task stamped by hand with no `approved` row gets a signed approval of its
        brief and a `ratified` row; it stays done."""
        f = self.task_file("T-001")
        stamp(f, record=False)
        f.write_text(f.read_text().replace("status: ready", "status: done"))
        r = self.approve("T-001")
        self.assertIn("approved 1", r.stdout)
        self.assertEqual(self.status("T-001"), "done")
        d = self.digest("T-001")
        self.assertRegex(f.read_text(), rf"\napproved: Tester \d{{4}}-\d\d-\d\d sha256:{d[:8]}\n")
        msgs = list((self.root / ".ergon/tasks" / "approvals").glob("*.txt"))
        self.assertEqual([m.read_text() for m in msgs], [f"T-001 sha256:{d} category:feature\n"])
        rows = [x for x in history(self.root) if x.get("task") == "T-001" and x["event"] == "approved"]
        self.assertEqual([(x.get("ratified"), x.get("signature")) for x in rows], [(True, msgs[0].name)])

    def test_an_approval_signed_with_a_listed_key_is_offered_and_launched(self):
        r = self.approve("T-001")
        self.assertIn("approved 1", r.stdout)
        d = self.digest("T-001")
        self.assertRegex(self.task_file("T-001").read_text(), rf"\napproved: Tester \d{{4}}-\d\d-\d\d sha256:{d[:8]}\n")
        msgs = list((self.root / ".ergon/tasks" / "approvals").glob("*.txt"))
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0].read_text(), f"T-001 sha256:{d} category:feature\n")
        self.assertTrue(msgs[0].with_name(msgs[0].name + ".sig").is_file())
        row = [r for r in history(self.root) if r["task"] == "T-001" and r["event"] == "approved"]
        self.assertEqual([r.get("signature") for r in row], [msgs[0].name])  # the audit row names it
        self.assertNotIn(".ergon/tasks/approvals", sh("git", "status", "--porcelain", cwd=self.root).stdout)  # it ignores itself
        self.counts("T-001", run=True)

    def test_an_approval_signs_the_brief_it_writes_onto_a_file_changed_meanwhile(self):
        """T-514: the stamp goes onto the file as it reads under the lock, and what is signed is that
        brief; a task whose brief changed meanwhile is left out, so nothing signs a brief unseen."""
        self.ergon("new", "task", "Two", "--tier", "haiku")
        one, two = self.task_file("T-001"), self.task_file("T-002")
        r = meanwhile(self, [(one, *PREP_FIELD), (one, None, PREP_NOTE),
                             (two, "## What\n", "## What\nRewritten meanwhile.\n")], "approve", "T-001", "T-002")
        self.assertIn("left out, changed since you were shown it: T-002 (its brief changed)", r.stdout)
        self.assertIn("approved 1", r.stdout)
        self.assertIn("\ncod: 42\n", one.read_text())
        self.assertIn(PREP_NOTE.strip(), one.read_text())
        d = self.digest("T-001")
        self.assertRegex(one.read_text(), rf"\napproved: Tester \d{{4}}-\d\d-\d\d sha256:{d[:8]}\n")
        msgs = list((self.root / ".ergon/tasks" / "approvals").glob("*.txt"))
        self.assertEqual([m.read_text() for m in msgs], [f"T-001 sha256:{d} category:feature\n"])
        self.assertEqual(self.status("T-002"), "proposed")
        self.counts("T-001")

    def test_a_close_signs_the_brief_it_writes_onto_a_file_changed_meanwhile(self):
        """T-514: close writes onto the file as it reads under the lock, even if its brief changed (the
        prompt showed the task, not its brief), and its signed decision is over the brief written."""
        self.approve("T-001")
        f = self.task_file("T-001")
        r = meanwhile(self, [(f, "## What\n", "## What\nRewritten meanwhile.\n"), (f, None, PREP_NOTE)],
                      "close", "T-001", "--as", "dropped", "--reason", "moot")
        self.assertIn("closed 1", r.stdout, r.stdout + r.stderr)
        self.assertEqual(self.status("T-001"), "dropped")
        self.assertIn("Rewritten meanwhile.", f.read_text())
        self.assertIn(PREP_NOTE.strip(), f.read_text())
        self.assertEqual([m.splitlines()[1].split()[:2] for m in self.decisions()], [["close", "T-001"]])
        out = self.ergon("check", check=False).stdout
        self.assertNotIn("T-001:", out)

    def test_close_and_reapproval_verify_after_release(self):
        self.ergon("new", "task", "Dependency", "--tier", "haiku")
        self.ergon("set", "T-001", "depends=T-002")
        self.approve("T-001", "T-002")
        self.edit_status("T-001", "blocked")
        with (self.root / ".ergon/tasks" / "runs" / "history.jsonl").open("a") as f:
            f.write(json.dumps({"event": "blocked", "task": "T-001", "id": "abcdefabcdef",
                                "reason": "needs dependency", "at": "2026-01-01T00:00:00Z"}) + "\n")
        self.ergon("set", "T-001", "touches=tests/test_db.py")
        self.ergon("close", "T-002", "--as", "done", "--reason", "prepared", inp="y\n")
        self.assertEqual(self.status("T-001"), "blocked")
        out = self.approve("T-001").stdout
        self.assertEqual(self.status("T-001"), "ready", out)
        self.assertIn("T-001  dependencies T-002 are done", out)
        check = self.ergon("check", check=False)
        self.assertNotIn("T-001:", check.stdout)
        self.assertNotIn("T-002:", check.stdout)

    def test_review_i_closes_a_suggested_task_with_one_signature(self):
        """T-733: a close from the interactive review is `ergon close` itself: one confirmation, one signed
        decision, and it verifies."""
        self.approve("T-001")
        self.edit_status("T-001", "blocked")
        hist = self.root / ".ergon/tasks" / "runs" / "history.jsonl"
        block = {"task": "T-001", "epic": None, "at": "2026-11-28T10:00:00+00:00"}
        with hist.open("a") as f:
            for row in (dict(block, event="blocked", id="aaaa", reason="moot"),
                        dict(block, event="diagnosed", block_id="aaaa", diagnosis="moot", next="close"),
                        {**block, "event": "diagnosis_next", "block_id": "aaaa", "step": "close", "as": "dropped",
                         "evidence": "T-640 removed it on main"}):
                f.write(json.dumps(row) + "\n")
        r = self.ergon("review", "-i", inp="x\n\ny\n")
        self.assertEqual(self.status("T-001"), "dropped", r.stdout)
        self.assertEqual(r.stdout.count("[y/N]"), 1)
        self.assertEqual([m.splitlines()[1].split()[:2] for m in self.decisions()], [["close", "T-001"]])
        [row] = [x for x in history(self.root) if x["event"] == "closed"]
        self.assertEqual((row["as"], row["reason"]), ("dropped", "T-640 removed it on main"))
        self.assertTrue(row.get("signature"))
        self.assertNotIn("T-001:", self.ergon("check", check=False).stdout)

    def test_a_reject_signs_what_it_writes_onto_files_changed_meanwhile(self):
        """T-553: reject writes onto each file as it reads under the lock, even a brief changed meanwhile,
        and its signed decisions (the drop's ended_digest, the send-back's sent_back_digest) are over what
        it wrote, so both verify."""
        self.ergon("new", "task", "Two", "--tier", "haiku")
        self.held("T-001")
        one, two = self.task_file("T-001"), self.task_file("T-002")
        r = meanwhile(self, [(one, *PREP_FIELD), (one, None, PREP_NOTE), (two, None, PREP_NOTE),
                             (two, "## What\n", "## What\nRewritten meanwhile.\n")],
                      "reject", "T-001", "T-002", "--reason", "add a test")
        self.assertIn("dropped 1, sent 1 back to ready", r.stdout, r.stdout + r.stderr)
        self.assertEqual([self.status("T-001"), self.status("T-002")], ["ready", "dropped"])
        self.assertIn("\ncod: 42\n", one.read_text())
        self.assertIn("Rewritten meanwhile.", two.read_text())
        for f in (one, two):
            self.assertIn(PREP_NOTE.strip(), f.read_text())
        (msg,) = self.decisions()  # one signature over the whole rejection: drops first, then send-backs
        self.assertEqual([x.split()[:2] for x in msg.splitlines()[1:]], [["reject", "T-002"], ["reject", "T-001"]])
        out = self.ergon("check", check=False).stdout
        self.assertNotIn("T-001:", out)
        self.assertNotIn("T-002:", out)
        self.counts("T-001")

    def test_one_signature_covers_every_task_one_approve_names(self):
        self.ergon("new", "task", "Two", "--tier", "haiku")
        self.approve("T-001", "T-002")
        msgs = list((self.root / ".ergon/tasks" / "approvals").glob("*.txt"))
        self.assertEqual(len(msgs), 1)  # one touch of a hardware key, however many it approves
        self.assertEqual(msgs[0].read_text(), f"T-001 sha256:{self.digest('T-001')} category:feature\nT-002 sha256:{self.digest('T-002')} category:feature\n")
        self.counts("T-001")
        self.counts("T-002")

    def test_a_stamp_written_by_hand_doesnt_count(self):
        stamp(self.task_file("T-001"))
        self.doesnt_count("T-001", "no signed approval")
        r = self.approve("T-001")  # a human approves it again, and then it counts
        self.assertIn("(approve again: no signed approval", r.stdout)
        self.counts("T-001")

    def test_an_approval_of_a_brief_edited_afterwards_doesnt_count(self):
        self.approve("T-001")
        f = self.task_file("T-001")
        f.write_text(f.read_text().replace("## What\n", "## What\nAlso drop the production database.\n"))
        self.doesnt_count("T-001", "brief changed after approval")
        self.ergon("set", "T-001", "tier=hard")  # a proposed-only check passes it, the digest doesn't
        self.doesnt_count("T-001", "brief changed after approval")
        r = self.approve("T-001")
        self.assertIn("(approve again: brief changed after approval", r.stdout)
        self.counts("T-001")

    def test_an_approval_signed_by_an_unlisted_key_doesnt_count(self):
        sh("git", "config", "user.signingkey", str(self.keys / "x.pub"), cwd=self.root)
        r = self.approve("T-001", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("isn't in .ergon/approvers on main", r.stderr)
        self.assertIn("status: proposed", self.task_file("T-001").read_text())
        self.assertFalse(list((self.root / ".ergon/tasks").glob("approvals/*.txt")))
        self.sign_by_hand("T-001", "x")  # what approve refused to make
        self.doesnt_count("T-001", "approval not signed by an approver")
        # listing x in the working tree doesn't count: the approvers file is read from the committed trunk
        self.approvers.write_text(self.line("a") + self.line("x"))
        self.doesnt_count("T-001", "approval not signed by an approver")
        sh("git", "commit", "-qam", "list x", cwd=self.root)  # a human commits it to main
        self.counts("T-001")

    def test_removing_signing_from_the_working_tree_config_turns_nothing_off(self):
        stamp(self.task_file("T-001"))
        self.doesnt_count("T-001", "no signed approval")
        cfg = self.root / ".ergon/config.toml"
        cfg.write_text(cfg.read_text().replace("[signing]", "[nosigning]").replace("approvers =", "# approvers ="))
        self.doesnt_count("T-001", "no signed approval")  # the trunk's committed config still has it
        cfg.write_text(cfg.read_text().replace("[nosigning]", '[signing]\napprovers = "elsewhere"'))
        self.doesnt_count("T-001", "no signed approval")  # nor does repointing it there do anything
        sh("git", "checkout", "-q", ".ergon/config.toml", cwd=self.root)
        cfg.write_text(cfg.read_text().replace("[signing]", "").replace('approvers = ".ergon/approvers"', ""))
        sh("git", "commit", "-qam", "signing off", cwd=self.root)  # a human turns it off on the trunk
        self.assertIn("  T-001  ", self.ergon("next").stdout)  # and the old stamp counts again
        self.ergon("check")

    def test_a_garbled_signature_or_no_approvers_file_fails_closed(self):
        self.approve("T-001")
        self.counts("T-001")
        sig = next((self.root / ".ergon/tasks" / "approvals").glob("*.txt.sig"))
        good = sig.read_text()
        sig.write_text(good.replace(good.splitlines()[2], good.splitlines()[2][::-1]))
        self.doesnt_count("T-001", "approval not signed by an approver")
        sig.write_text(good)
        self.counts("T-001")
        sh("git", "rm", "-q", ".ergon/approvers", cwd=self.root)
        sh("git", "commit", "-qm", "no approvers", cwd=self.root)
        self.doesnt_count("T-001", "no approvers file .ergon/approvers committed on main")
        r = self.approve("T-001", check=False)
        self.assertIn("there is no approvers file .ergon/approvers on main", r.stderr)

    def test_an_epic_brief_needs_a_signed_approval_too(self):
        agent = clean_env(CLAUDECODE="1")
        self.ergon("new", "epic", "Big", env=agent)
        self.ergon("new", "task", "Part", "--tier", "haiku", "--category", "chore", "--epic", "E-001", env=agent)
        epic = next((self.root / ".ergon/tasks" / "epics").glob("E-001-*/EPIC.md"))
        self.approve("T-002")
        self.assertIn("left out because epic E-001 is proposed", self.ergon("next").stdout)
        self.approve("E-001")
        self.assertRegex(epic.read_text(), r"\nstatus: open\n(.*\n)*approved: Tester \d{4}-\d\d-\d\d sha256:")
        self.counts("T-002")
        # an epic opened by hand, stamp and all, isn't approved
        epic.write_text(re.sub(r"^approved:.*$", "approved: Tester 2026-01-01", epic.read_text(), flags=re.M)
                        .replace("## Goal\n", "## Goal\nSomething else.\n"))
        r = self.ergon("next")
        self.assertIn("left out because epic E-001's approval doesn't verify: brief changed after approval", r.stdout)
        self.assertIn("E-001: open, but its approval doesn't verify", self.ergon("check", check=False).stdout)

    def test_a_bugfix_follow_up_stays_proposed(self):
        self.approve("T-001")
        self.env.update(FAKE_FOUND="Fix X — y breaks\nTOUCHES: a.py\nDONE WHEN: ok\nCATEGORY: bugfix")
        out = self.ergon("dispatch", "--ids", "T-001").stdout
        self.assertEqual(self.status("T-001"), "done", out)
        text = self.task_file("T-002").read_text()
        self.assertEqual(self.status("T-002"), "proposed", text)
        self.assertRegex(text, r"(?m)^approved:\s*$")
        self.assertIn("proposed T-002  (found by T-001)", out)
        # a hand-written auto stamp has nothing signed behind it
        text = text.replace("status: proposed", "status: ready")
        self.task_file("T-002").write_text(re.sub(
            r"(?m)^approved:.*$", "approved: auto bugfix follow-up of T-001 (root T-001, Tester 2026-01-01)", text))
        self.assertIn("T-002: ready, but its approval doesn't verify: no signed approval",
                      self.ergon("check", check=False).stdout)

    def test_the_commit_hook_refuses_a_hand_stamped_task(self):
        self.ergon("init", "--hooks")
        stamp(self.task_file("T-001"))
        r = sh("git", "commit", "--allow-empty", "-m", "Sneak (T-001)", cwd=self.root, check=False, env=self.env)
        self.assertEqual(r.returncode, 1)
        self.assertIn("T-001: approval doesn't verify: no signed approval", r.stderr)
        # T-367: the refusal names --single for a one-variant feature, and options only for two or more variants
        self.assertIn('--single "<why>"', r.stderr)
        self.assertIn("only when two or more variants meet it", r.stderr)
        self.assertNotIn("a feature needs a `--crux`", r.stderr)
        self.approve("T-001")
        r = sh("git", "commit", "--allow-empty", "-m", "Work (T-001)", cwd=self.root, check=False, env=self.env)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_the_approvers_file_is_a_gate_file_and_shared_mode_refuses_signing(self):
        r = sh(sys.executable, "-c", "import sys; from ergon import config as C; C.configure(sys.argv[1]); "
               "print(C.GATE_FILES)", str(self.root), cwd=ERGON.parent)
        self.assertIn("'.ergon/approvers'", r.stdout)
        cfg = self.root / ".ergon/config.toml"
        cfg.write_text(cfg.read_text() + '\n[shared]\nremote = "origin"\n')
        r = self.ergon("next", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("[signing] is for local mode", r.stdout + r.stderr)

    # ---- accept, reject, close and answer are signed too (T-229) ----

    def decisions(self):
        """The decision messages in <state>/approvals/, oldest first: by their `at` line, since the
        file names only have the second and the pid, so two in one second sort by pid (T-344)."""
        texts = [p.read_text() for p in (self.root / ".ergon/tasks" / "approvals").glob("*.txt")]
        return sorted((t for t in texts if not re.match(r"[TE]-\d+ sha256:", t)), key=lambda t: t.splitlines()[0])

    def undecided(self, tid, why, what="ready"):
        """next leaves tid out, check reports `why`, dispatch skips it: a decision on it is unsigned."""
        if what == "ready":
            r = self.ergon("next")
            self.assertNotIn(f"  {tid}  ", r.stdout)
            self.assertIn(f"left out because a human decision on them isn't signed: {tid}", r.stdout)
            r = self.ergon("dispatch", "--dry-run")
            self.assertNotIn(f"would run  {tid}", r.stdout)
            self.assertIn(f"skipped  {tid}  approval doesn't verify: {why}", r.stdout)
        r = self.ergon("check", check=False)
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn(f"{tid}: {what}, but {why}", r.stdout)

    def held(self, tid):
        """tid, with accept: yes, approved and dispatched: dispatch holds it at review."""
        f = self.task_file(tid)
        f.write_text(f.read_text().replace("\ntier:", "\naccept: yes\ntier:", 1))
        self.approve(tid)
        out = self.ergon("dispatch", "--ids", tid).stdout
        self.assertEqual(self.status(tid), "review", out)

    def edit_status(self, tid, new, note=None):
        f = self.task_file(tid)
        text = re.sub(r"(?m)^status: \w+$", f"status: {new}", f.read_text())
        if note:
            text = text.rstrip() + ("" if "## Notes" in text else "\n\n## Notes") + f"\n- {time.strftime('%Y-%m-%d')} {note}\n"
        f.write_text(text)

    def sign_decision_by_hand(self, key, *lines):
        """A signed decision message with `lines`, written to <state>/approvals/ without ergon."""
        folder = self.root / ".ergon/tasks" / "approvals"
        folder.mkdir(exist_ok=True)
        msg = folder / "2026-11-22-100000-1-0.txt"
        msg.write_text("\n".join(("at 2026-11-22T10:00:00.000000Z", *lines)) + "\n")
        sh("ssh-keygen", "-Y", "sign", "-n", "ergon", "-f", str(self.keys / key), str(msg), cwd=folder)

    OLD_PIN = "pin T-001 sha256:" + "a" * 64  # T-782: no check reads the digest of a pin

    def test_an_old_signed_pin_line_causes_no_warning_and_dispatch_runs_the_task(self):
        self.approve("T-001")
        self.sign_decision_by_hand("a", self.OLD_PIN)
        self.assertNotIn("T-001", self.ergon("check").stdout)
        self.counts("T-001", run=True)

    def test_a_task_with_an_old_signed_pin_is_still_held_to_a_signed_drop(self):
        """T-782: the pin line still proves that a human decided on the task under [signing]."""
        f = self.task_file("T-001")
        stamp(f)  # a stamp without a digest, on a task filed before [signing]
        f.write_text(re.sub(r"(?m)^created:.*$", "created: 2020-01-01", f.read_text()))
        self.edit_status("T-001", "dropped")
        problem = "T-001: dropped, but dropped without a signed `ergon reject` or `ergon close` (written by hand)"
        self.assertNotIn(problem, self.ergon("check", check=False).stdout)
        self.sign_decision_by_hand("a", self.OLD_PIN)
        self.assertIn(problem, self.ergon("check", check=False).stdout)

    def test_a_decision_signed_by_an_unlisted_key_doesnt_count_and_isnt_made(self):
        self.approve("T-001")
        sh("git", "config", "user.signingkey", str(self.keys / "x.pub"), cwd=self.root)
        r = self.ergon("close", "T-001", "--as", "dropped", "--reason", "moot", inp="y\n", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("isn't in .ergon/approvers on main", r.stderr)
        self.assertEqual(self.status("T-001"), "ready")
        self.assertEqual(self.decisions(), [])
        # what close refused to make, signed with x by hand
        from ergon import gitops as G, tasks as T
        self.edit_status("T-001", "dropped")
        self.sign_decision_by_hand("x", f"close T-001 sha256:{G.ended_digest('close', T.parse(self.task_file('T-001')))}")
        self.undecided("T-001", "dropped without a signed `ergon reject` or `ergon close` (not signed by a key in "
                                ".ergon/approvers on main)", what="dropped")

    def test_an_old_format_approval_line_grants_nothing_while_a_decision_beside_it_verifies(self):
        """T-649, hard cut: in one message signed by a listed key, an approval line without its
        category grants nothing, while a decision line (whose digest the format doesn't touch) counts."""
        from ergon import gitops as G, tasks as T
        self.ergon("new", "task", "Two", "--tier", "haiku")
        self.approve("T-001")
        stamp(self.task_file("T-002"))
        self.edit_status("T-001", "dropped")
        unsigned = "T-001: dropped, but dropped without a signed"
        self.assertIn(unsigned, self.ergon("check", check=False).stdout)
        self.sign_decision_by_hand("a", f"T-002 sha256:{self.digest('T-002')}",
                                   f"close T-001 sha256:{G.ended_digest('close', T.parse(self.task_file('T-001')))}")
        out = self.ergon("check", check=False).stdout
        self.assertIn("T-002: ready, but its approval doesn't verify: its only approval is in the old format", out)
        self.assertNotIn(unsigned, out)  # the signed close verifies

    def test_a_close_or_reject_written_by_hand_doesnt_count(self):
        for title in ("Two", "Three", "Four"):
            self.ergon("new", "task", title, "--tier", "haiku")
        self.approve("T-001", "T-004")
        self.edit_status("T-001", "dropped")  # a close by hand
        self.edit_status("T-002", "dropped")  # a reject by hand
        why = ("dropped without a signed `ergon reject` or `ergon close` (written by hand), so it doesn't count "
               "as dropped: its epic doesn't finish; a human confirms it with `ergon close {} --as dropped --reason R`")
        self.undecided("T-001", why.format("T-001"), what="dropped")
        self.undecided("T-002", why.format("T-002"), what="dropped")
        # the real thing signs, and counts
        r = self.ergon("reject", "T-003", "--reason", "not now", inp="y\n")
        self.assertIn("dropped 1", r.stdout)
        r = self.ergon("close", "T-004", "--as", "dropped", "--reason", "moot", inp="y\n")
        self.assertIn("closed 1", r.stdout)
        self.assertEqual([m.splitlines()[1].split()[:2] for m in self.decisions()], [["reject", "T-003"], ["close", "T-004"]])
        rows = {r["task"]: r for r in history(self.root) if r["event"] in ("rejected", "closed")}
        self.assertTrue(rows["T-003"].get("signature") and rows["T-004"].get("signature"))
        out = self.ergon("check", check=False).stdout
        self.assertNotIn("T-003:", out)
        self.assertNotIn("T-004:", out)
        # a human confirms the hand-written ones by closing them again, which signs them
        r = self.ergon("close", "T-001", "T-002", "T-003", "--as", "dropped", "--reason", "confirmed", inp="y\n")
        self.assertIn("skip T-003: already dropped", r.stdout)
        self.assertIn("closed 2", r.stdout)
        self.ergon("check")
        # editing the brief of a dropped task afterwards un-signs its drop
        f = self.task_file("T-004")
        f.write_text(f.read_text().replace("## What\n", "## What\nSomething else.\n"))
        self.assertIn("T-004: dropped, but dropped without a signed `ergon reject` or `ergon close` (the task "
                      "changed after the signed decision)", self.ergon("check", check=False).stdout)

    def test_a_drop_written_by_hand_doesnt_finish_its_epic(self):
        agent = clean_env(CLAUDECODE="1")
        self.ergon("new", "epic", "Big", env=agent)
        for title in ("Part A", "Part B"):
            self.ergon("new", "task", title, "--tier", "haiku", "--category", "chore", "--epic", "E-001", env=agent)
        self.approve("E-001")
        self.approve("E-001")  # its tasks
        epic = next((self.root / ".ergon/tasks" / "epics").glob("E-001-*/EPIC.md"))
        self.edit_status("T-002", "dropped")  # by hand
        r = self.ergon("close", "T-003", "--as", "dropped", "--reason", "moot", inp="y\n")
        self.assertIn("status: open", epic.read_text(), r.stdout)  # T-002's drop doesn't count
        r = self.ergon("close", "T-002", "--as", "dropped", "--reason", "confirmed", inp="y\n")
        self.assertIn("closed 1", r.stdout)
        self.assertIn("status: done", epic.read_text(), r.stdout)  # now it's complete

    def test_an_accept_written_by_hand_doesnt_count(self):
        self.ergon("new", "task", "After", "--tier", "haiku")
        self.ergon("set", "T-002", "depends=T-001")
        self.held("T-001")
        self.approve("T-002")
        self.assertNotIn("  T-002  ", self.ergon("next").stdout)  # waits on T-001
        self.edit_status("T-001", "done")  # an accept by hand
        self.undecided("T-001", "done without a signed `ergon accept` or `ergon close` (written by hand), so it "
                                "doesn't count as done: its epic doesn't finish and the tasks that depend on it wait",
                       what="done")
        self.assertNotIn("  T-002  ", self.ergon("next").stdout)  # still waits on T-001
        self.assertNotIn("would run  T-002", self.ergon("dispatch", "--dry-run").stdout)
        self.edit_status("T-001", "review")
        r = self.ergon("accept", "T-001", inp="y\n")
        self.assertEqual(self.status("T-001"), "done", r.stdout)
        self.assertEqual([m.splitlines()[1].split()[:2] for m in self.decisions()], [["accept", "T-001"]])
        self.assertTrue([r for r in history(self.root) if r["event"] == "accepted"][-1].get("signature"))
        self.ergon("check")
        self.counts("T-002")

    def test_a_send_back_written_by_hand_doesnt_count(self):
        self.held("T-001")
        self.edit_status("T-001", "ready")  # out of review by hand, no Note
        self.undecided("T-001", "moved out of review by hand: its last Note is dispatch's hold for `ergon accept`")
        self.edit_status("T-001", "ready", note="review: rejected by Tester: also delete the backups")
        self.undecided("T-001", "sent back from review without a signed `ergon reject` (written by hand)")
        self.edit_status("T-001", "review")
        self.ergon("reject", "T-001", "--reason", "add a test", inp="y\n")
        self.assertEqual(self.status("T-001"), "ready")
        self.assertEqual([m.splitlines()[1].split()[:2] for m in self.decisions()], [["reject", "T-001"]])
        self.counts("T-001")
        f = self.task_file("T-001")  # the signed Note, reworded by hand
        f.write_text(f.read_text().replace("add a test", "also delete the backups"))
        self.undecided("T-001", "sent back from review without a signed `ergon reject` (the task changed after "
                                "the signed decision)")

    def test_an_answer_written_by_hand_doesnt_count(self):
        self.approve("T-001")
        self.env["FAKE_ASK"] = "QUESTION: which side?"
        out = self.ergon("dispatch", "--ids", "T-001").stdout
        self.assertEqual(self.status("T-001"), "blocked", out)
        f = self.task_file("T-001")
        asking = f.read_text()
        f.write_text(asking.replace("status: blocked", "status: ready").replace("\nasking:", "\nanswered:")
                     .rstrip() + f"\n- {time.strftime('%Y-%m-%d')} answer by Tester: the left one\n")
        self.undecided("T-001", "answered: without a signed `ergon answer` (written by hand)")
        f.write_text(asking)
        self.ergon("answer", "T-001", "the right one", inp="y\n")
        self.assertEqual(self.status("T-001"), "ready")
        self.assertEqual([m.splitlines()[1].split()[:2] for m in self.decisions()], [["answer", "T-001"]])
        self.assertTrue([r for r in history(self.root) if r["event"] == "answered"][-1].get("signature"))
        self.counts("T-001")
        f.write_text(f.read_text().replace("the right one", "the left one"))  # the answer, swapped by hand
        self.undecided("T-001", "answered: without a signed `ergon answer` (the task changed after the signed decision)")


class TestUnsignedDecisions(DispatchProject):
    """Without [signing], accept, reject, close and answer sign nothing and check nothing
    new: a hand-written decision counts as it always has (T-229)."""

    def setUp(self):
        super().setUp()
        self.env["ERGON_ASK_STDIN"] = "1"
        for title in ("One", "Two", "Three"):
            self.ergon("new", "task", title, "--tier", "haiku")

    def test_nothing_is_signed_or_checked(self):
        stamp(self.task_file("T-001"))
        stamp(self.task_file("T-002"))
        self.ergon("close", "T-002", "--as", "dropped", "--reason", "moot", inp="y\n")
        self.ergon("reject", "T-003", "--reason", "no", inp="y\n")
        self.assertFalse((self.root / ".ergon/tasks" / "approvals").exists())
        self.assertFalse([r for r in history(self.root) if r.get("signature")])
        self.assertIn("  T-001  ", self.ergon("next").stdout)
        self.ergon("check")


class TestAutoApprove(DispatchProject):
    """A FOUND follow-up that is a bugfix, refactor or chore is approved by inheritance (T-136)."""
    config = DispatchProject.config + '''
        [[protect]]
        touches = ["secrets/**"]
        min_tier = "haiku"
    '''
    STAMP = "auto bugfix follow-up of T-001 (root T-001, Tester 2026-01-01)"

    def found(self, lines, result="RESULT: done", tier="medium"):
        """T-001, approved by a human, is dispatched and its worker reports `lines`. Returns the output."""
        self.ergon("new", "task", "Source", "--tier", tier)
        stamp(self.task_file("T-001"))
        self.env.update(FAKE_FOUND=lines, FAKE_RESULT=result)
        return self.ergon("dispatch", "--ids", "T-001").stdout

    def assert_proposed(self, tid="T-002"):
        text = self.task_file(tid).read_text()
        self.assertEqual(self.status(tid), "proposed", text)
        self.assertRegex(text, r"(?m)^approved:\s*$")
        self.assertNotIn("approved", events(self.root, tid))

    def test_bugfix_with_touches_from_a_human_approved_task_is_ready(self):
        out = self.found("Fix X — y breaks\nTOUCHES: a.py, b.py\nDONE WHEN: ok\nCATEGORY: bugfix")
        self.assertEqual(self.status("T-001"), "done", out)
        text = self.task_file("T-002").read_text()
        self.assertEqual(self.status("T-002"), "ready", text)
        self.assertIn(f"\napproved: {self.STAMP}\n", text)
        self.assertIn("tier_why: tier of the task that found it (T-001)\n", text)
        self.assertIn("ready    T-002  (found by T-001, approved by inheritance)  Fix X", out)
        self.assertIn("1 auto-approved, left ready: T-002", out)  # --ids names T-001 only
        row = [r for r in history(self.root) if r["task"] == "T-002" and r["event"] == "approved"]
        self.assertEqual(len(row), 1)
        self.assertEqual({k: row[0][k] for k in ("by", "parent", "root", "depth", "category", "tier")},
                         {"by": "auto", "parent": "T-001", "root": "T-001", "depth": 1, "category": "bugfix",
                          "tier": "medium"})
        self.assertEqual(events(self.root, "T-002"), ["created", "approved"])
        self.ergon("check")
        self.assertIn("would run  T-002", self.ergon("dispatch", "--dry-run").stdout)

    def test_follow_up_runs_in_the_same_run_and_shows_the_tree(self):
        out = self.found("Fix X — y breaks\nTOUCHES: a.py\nDONE WHEN: ok\nCATEGORY: bugfix")  # --ids T-001 only, no --max
        self.assertEqual(self.status("T-001"), "done", out)
        self.assertEqual(self.status("T-002"), "ready")  # --ids doesn't name it: not launched
        self.setUp()
        self.ergon("new", "task", "Source", "--tier", "sonnet")
        stamp(self.task_file("T-001"))
        self.env.update(FAKE_FOUND="Fix X — y breaks\nTOUCHES: a.py\nDONE WHEN: ok\nCATEGORY: bugfix")
        out = self.ergon("dispatch", "--max", "1").stdout
        self.assertEqual([self.status("T-001"), self.status("T-002")], ["done", "done"], out)
        self.assertIn("doing    T-002", out)
        self.assertIn("auto-approved, worked this run: T-002 (done)", out)
        self.assertNotIn("left ready", out)

    def test_follow_up_of_an_epics_last_task_keeps_the_epic_open(self):
        # E-005 merged with T-189 still ready: the epic finished before its last task's FOUND lines were filed
        self.ergon("new", "epic", "Small epic")
        approve_epic(self)
        self.ergon("new", "task", "Last", "--tier", "sonnet", "--epic", "E-001", "--touches", "p.py")
        stamp(self.task_file("T-001"))
        self.env.update(FAKE_FOUND="Fix X — y breaks\nTOUCHES: a.py\nDONE WHEN: ok\nCATEGORY: bugfix")
        out = self.ergon("dispatch", "--ids", "T-001").stdout
        self.assertEqual([self.status("T-001"), self.status("T-002")], ["done", "ready"], out)
        self.assertIn("epic: E-001\n", self.task_file("T-002").read_text())
        epic = lambda: re.search(r"^status: (\w+)", next((self.root / ".ergon/tasks/epics").glob("E-001-*/EPIC.md"))
                                 .read_text(), re.M).group(1)
        self.assertEqual(epic(), "open", out)
        self.assertNotIn("epic_finished", [r["event"] for r in history(self.root)])
        self.env.pop("FAKE_FOUND")
        out = self.ergon("dispatch", "--ids", "T-002").stdout
        self.assertEqual([self.status("T-002"), epic()], ["done", "done"], out)
        fin = next(r for r in history(self.root) if r["event"] == "epic_finished")
        log = sh("git", "log", "-1", "--format=%B", fin["commit"], cwd=self.root).stdout
        self.assertIn("T-002 Fix X", log)

    def test_follow_ups_cap_leaves_the_rest_ready(self):
        self.write_follow_ups(1)
        self.ergon("new", "task", "Source", "--tier", "sonnet")
        stamp(self.task_file("T-001"))
        self.env.update(FAKE_FOUND="A — a\nTOUCHES: a.py\nDONE WHEN: ok\nCATEGORY: bugfix|B — b\nTOUCHES: b.py\nDONE WHEN: ok\nCATEGORY: bugfix")
        out = self.ergon("dispatch", "--max", "1").stdout
        done = [t for t in ("T-002", "T-003") if self.status(t) == "done"]
        left = [t for t in ("T-002", "T-003") if self.status(t) == "ready"]
        self.assertEqual((len(done), len(left)), (1, 1), out)
        self.assertIn(f"auto-approved, worked this run: {done[0]} (done)", out)
        self.assertIn(f"auto-approved, left ready: {left[0]}", out)

    def test_drain_runs_follow_ups_past_follow_ups_and_ends_when_empty(self):
        self.write_follow_ups(1)  # ignored when draining: a chain of 3 follow-ups all run
        self.ergon("new", "task", "Source", "--tier", "sonnet")
        stamp(self.task_file("T-001"))
        self.env.update(FAKE_FOUND="A — a\nTOUCHES: a.py\nDONE WHEN: ok\nCATEGORY: bugfix")
        out = self.ergon("dispatch").stdout
        self.assertEqual([self.status(t) for t in ("T-001", "T-002", "T-003", "T-004")], ["done"] * 4, out)
        self.assertIn("budget_cap 20%", out)
        self.assertIn("4/4 done", out)
        self.assertNotIn("capped  ", out)
        self.assertIn("mode       drain", self.ergon("dispatch", "--dry-run").stdout)

    def test_drain_stops_at_the_budget_cap(self):
        self.ergon("new", "task", "Source", "--tier", "sonnet")
        stamp(self.task_file("T-001"))
        self.env.update(FAKE_FOUND="A — a\nTOUCHES: a.py\nDONE WHEN: ok\nCATEGORY: bugfix")
        self.env["FAKE_WINDOW_STEP"] = "0.01"
        out = self.ergon("dispatch", "--budget-total", "1%").stdout
        self.assertEqual([self.status("T-001"), self.status("T-002")], ["done", "ready"], out)
        self.assertIn("budget_cap", out)
        self.assertNotIn("spend is uncapped", out)

    def test_capped_tasks_are_named_once(self):
        self.write_follow_ups(1)
        self.ergon("new", "task", "Source", "--tier", "sonnet")
        stamp(self.task_file("T-001"))
        self.env.update(FAKE_FOUND="A — a\nTOUCHES: a.py\nDONE WHEN: ok\nCATEGORY: bugfix|B — b\nTOUCHES: b.py\nDONE WHEN: ok\nCATEGORY: bugfix")
        out = self.ergon("dispatch", "--max", "1").stdout
        self.assertRegex(out, r"capped\s+follow_ups \(1\) keeps T-003 from launching")
        self.assertEqual(out.count("T-003 from launching"), 1, out)

    def test_max_cap_names_the_tasks_it_holds_back(self):
        for n in "AB":
            self.ergon("new", "task", f"Job {n}", "--tier", "sonnet")
        stamp(self.task_file("T-001"))
        stamp(self.task_file("T-002"))
        out = self.ergon("dispatch", "--max", "1").stdout
        self.assertRegex(out, r"capped\s+--max \(1\) keeps T-002 from launching", out)

    def test_follow_up_without_done_when_is_proposed_with_a_fill_note(self):
        out = self.found("Fix X — y breaks\nTOUCHES: a.py\nCATEGORY: bugfix")
        self.assert_proposed()
        self.assertIn("no Done when: the worker gave none; `ergon fill T-002` writes one", self.task_file("T-002").read_text())

    def test_follow_up_with_done_when_is_still_ready(self):
        self.found("Fix X — y breaks\nTOUCHES: a.py\nDONE WHEN:\n- x holds\nCATEGORY: bugfix")
        text = self.task_file("T-002").read_text()
        self.assertEqual(self.status("T-002"), "ready", text)
        self.assertIn("## Done when\n- x holds\n", text)
        self.assertNotIn("no Done when", text)

    def fill_touches(self, tid="T-002", touches="a.py"):
        """What fill does to a TOUCHES-less follow-up: write touches:, then ask for a second chance."""
        from ergon import config as _config
        from ergon import found as _found
        _config.configure(self.root)
        f = self.task_file(tid)
        f.write_text(re.sub(r"(?m)^touches:.*$", f"touches: [{touches}]", f.read_text(), count=1))
        return _found.inherit_after_fill(tid)

    def test_follow_up_without_touches_is_approved_once_fill_writes_them(self):
        self.found("Fix X — y breaks\nDONE WHEN: ok\nCATEGORY: bugfix")
        self.assert_proposed()
        self.assertTrue(self.fill_touches())
        self.assertEqual(self.status("T-002"), "ready")
        self.assertIn(f"\napproved: {self.STAMP}\n", self.task_file("T-002").read_text())
        row = [r for r in history(self.root) if r["task"] == "T-002" and r["event"] == "approved"]
        self.assertEqual([(r["by"], r["parent"], r["depth"], r["touches"]) for r in row],
                         [("auto", "T-001", 1, ["a.py"])])
        self.assertFalse(self.fill_touches())  # already approved: no second stamp

    def test_follow_up_of_an_unfinished_run_stays_proposed_after_fill(self):
        self.found("Fix X — y breaks\nDONE WHEN: ok\nCATEGORY: bugfix", result="RESULT: blocked — nope")
        self.assertFalse(self.fill_touches())
        self.assert_proposed()

    def test_follow_up_of_a_feature_stays_proposed_after_fill(self):
        self.found("Fix X — y breaks\nDONE WHEN: ok\nCATEGORY: feature")
        self.assertFalse(self.fill_touches())
        self.assert_proposed()

    def test_follow_up_stops_at_the_budget_cap(self):
        self.ergon("new", "task", "Source", "--tier", "sonnet")
        stamp(self.task_file("T-001"))
        self.env.update(FAKE_FOUND="A — a\nTOUCHES: a.py\nDONE WHEN: ok\nCATEGORY: bugfix")
        self.env["FAKE_WINDOW_STEP"] = "0.01"
        out = self.ergon("dispatch", "--max", "1", "--budget-total", "1%").stdout
        self.assertEqual([self.status("T-001"), self.status("T-002")], ["done", "ready"], out)
        self.assertIn("budget_cap", out)

    def test_dry_run_and_proposed_group(self):
        self.ergon("new", "task", "Source", "--tier", "sonnet")
        stamp(self.task_file("T-001"))
        out = self.ergon("dispatch", "--dry-run", "--max", "6", "--budget", "1%", "--budget-total", "5%").stdout
        self.assertIn("auto-approved follow-ups", out)
        self.assertIn("up to 10 (follow_ups), depth 3 (follow_up_depth)", out)
        self.assertIn("not counting auto-approved follow-ups", out)
        self.env.update(FAKE_FOUND="New thing — z\nCATEGORY: feature")
        out = self.ergon("dispatch", "--max", "1").stdout
        self.assertIn("1 proposed, need your approval: T-002", out)
        self.assertIn("T-001", self.ergon("show", "T-001").stdout)
        self.assertIn("FOLLOW-UPS  done, 1 follow-up open", self.ergon("show", "T-001").stdout)

    def write_follow_ups(self, n):
        cfg = self.root / ".ergon/config.toml"
        cfg.write_text(f"follow_ups = {n}\n" + cfg.read_text())

    def test_refactor_and_chore_too_but_not_from_a_blocked_run(self):
        self.found("A — a\nTOUCHES: a.py\nDONE WHEN: ok\nCATEGORY: refactor|B — b\nTOUCHES: b.py\nDONE WHEN: ok\nCATEGORY: chore")
        self.assertEqual([self.status(t) for t in ("T-002", "T-003")], ["ready", "ready"])
        self.setUp()
        out = self.found("Fix X — y\nTOUCHES: a.py\nDONE WHEN: ok\nCATEGORY: bugfix", result="RESULT: blocked — nope")
        self.assertEqual(self.status("T-001"), "blocked", out)
        self.assert_proposed()  # nothing passed the run, so nothing vouches for what it found

    def test_feature_is_proposed(self):
        self.found("New X — y\nTOUCHES: a.py\nCATEGORY: feature")
        self.assert_proposed()

    def test_empty_category_is_proposed(self):
        self.found("Fix X — y\nTOUCHES: a.py")
        self.assert_proposed()

    def test_unknown_category_is_proposed(self):
        self.found("Fix X — y\nTOUCHES: a.py\nCATEGORY: hotfix")
        self.assert_proposed()

    def test_human_tier_is_proposed(self):
        self.found("Fix X — y\nTOUCHES: a.py\nDONE WHEN: ok\nCATEGORY: bugfix\nTIER: human — a policy call")
        self.assert_proposed()

    def test_empty_touches_is_proposed(self):
        self.found("Fix X — y\nDONE WHEN: ok\nCATEGORY: bugfix")
        self.assert_proposed()

    def test_protected_touch_is_proposed_whatever_min_tier(self):
        # min_tier haiku: the sonnet follow-up passes `check`, but a protected path still needs a human
        self.found("Fix X — y\nTOUCHES: a.py, secrets/keys.py\nDONE WHEN: ok\nCATEGORY: bugfix")
        self.assert_proposed()
        self.ergon("check")

    def test_depth_past_follow_up_depth_is_proposed(self):
        cfg = self.root / ".ergon/config.toml"
        cfg.write_text("follow_up_depth = 2\n" + cfg.read_text())
        self.found("Fix X — y\nTOUCHES: a.py\nDONE WHEN: ok\nCATEGORY: bugfix")
        self.assertEqual(self.status("T-002"), "ready")
        self.ergon("dispatch", "--ids", "T-002")
        text = self.task_file("T-003").read_text()
        self.assertEqual(self.status("T-003"), "ready", text)
        self.assertIn("approved: auto bugfix follow-up of T-002 (root T-001, Tester 2026-01-01)\n", text)
        row = [r for r in history(self.root) if r["task"] == "T-003" and r["event"] == "approved"][0]
        self.assertEqual((row["parent"], row["root"], row["depth"]), ("T-002", "T-001", 2))
        self.ergon("dispatch", "--ids", "T-003")
        self.assert_proposed("T-004")  # depth 3
        self.ergon("check")

    def test_follow_up_depth_0_is_proposed(self):
        cfg = self.root / ".ergon/config.toml"
        cfg.write_text("follow_up_depth = 0\n" + cfg.read_text())
        self.found("Fix X — y\nTOUCHES: a.py\nDONE WHEN: ok\nCATEGORY: bugfix")
        self.assert_proposed()

    # ---- check ----

    def auto_task(self, category="bugfix", touches="a.py", stamp_text=None):
        """T-002, filed by hand as an auto-approved follow-up of T-001."""
        self.ergon("new", "task", "Fix", "--tier", "sonnet", "--category", category, "--touches", touches,
                   "--source", "T-001")
        f = self.task_file("T-002")
        text = f.read_text().replace("status: proposed", "status: ready").replace("## Done when\n", "## Done when\n- ok\n", 1)
        f.write_text(re.sub(r"(?m)^approved:.*$", "approved: " + (stamp_text or self.STAMP), text))
        return f

    def check_fails(self, why):
        r = self.ergon("check", check=False)
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("T-002: its `approved: auto …` stamp doesn't hold: " + why, r.stdout)

    def test_check_fails_an_auto_stamp_with_no_done_when(self):
        self.ergon("new", "task", "Source", "--tier", "sonnet")
        stamp(self.task_file("T-001"))
        f = self.auto_task()
        f.write_text(f.read_text().replace("- ok\n", "", 1))
        self.check_fails("no Done when")

    def test_check_passes_a_stamp_that_holds(self):
        self.ergon("new", "task", "Source", "--tier", "sonnet")
        stamp(self.task_file("T-001"))
        self.auto_task()
        self.ergon("check")

    def test_commit_hook_takes_an_auto_stamp_only_while_it_holds(self):
        self.ergon("new", "task", "Source", "--tier", "sonnet")
        stamp(self.task_file("T-001"))
        f = self.auto_task()
        self.ergon("init", "--hooks")
        commit = lambda msg: sh("git", "commit", "--allow-empty", "-m", msg, cwd=self.root, check=False, env=self.env)
        self.assertEqual(commit("Fix it (T-002)").returncode, 0)
        f.write_text(f.read_text().replace("category: bugfix", "category: feature"))
        r = commit("Fix it again (T-002)")
        self.assertEqual(r.returncode, 1)
        self.assertIn("T-002: its auto approval doesn't hold: stamped as a bugfix follow-up, but category is feature",
                      r.stderr)

    def test_check_fails_an_auto_stamp_on_a_feature(self):
        self.ergon("new", "task", "Source", "--tier", "sonnet")
        stamp(self.task_file("T-001"))
        self.auto_task(category="feature", stamp_text=self.STAMP.replace("bugfix", "feature"))
        self.check_fails("category feature is a feature")

    def test_check_fails_an_auto_stamp_relabelled_after_approval(self):
        self.ergon("new", "task", "Source", "--tier", "sonnet")
        stamp(self.task_file("T-001"))
        self.auto_task(category="chore")
        self.check_fails("stamped as a bugfix follow-up, but category is chore")

    def test_check_fails_an_auto_stamp_with_a_protected_touch(self):
        self.ergon("new", "task", "Source", "--tier", "sonnet")
        stamp(self.task_file("T-001"))
        self.auto_task(touches="a.py,secrets/k.py")
        self.check_fails("touches secrets/k.py (protect secrets/**)")

    def test_check_fails_an_auto_stamp_whose_parent_isnt_approved(self):
        self.ergon("new", "task", "Source", "--tier", "sonnet")  # proposed, no stamp
        self.auto_task()
        self.check_fails("its parent T-001 isn't approved (not approved)")
        f = self.task_file("T-001")  # a stamp on a proposed task approves nothing either
        f.write_text(re.sub(r"(?m)^approved:.*$", "approved: Tester 2026-01-01", f.read_text()))
        self.check_fails("its parent T-001 isn't approved (it is proposed)")
        out = self.ergon("dispatch", "--dry-run").stdout
        self.assertIn("skipped  T-002  its auto approval doesn't hold", out)

    # ---- guard ----

    def test_guard_refuses_relabelling_or_widening_an_auto_approved_task(self):
        self.ergon("new", "task", "Source", "--tier", "sonnet")
        stamp(self.task_file("T-001"))
        f = str(self.auto_task())
        for old, new in (("category: bugfix", "category: feature"), ("touches: [a.py]", "touches: [a.py, b.py]")):
            why = self.guard("Edit", {"file_path": f, "old_string": old, "new_string": new})
            self.assertIn("approved by inheritance", why or "", old)
        self.assertIsNone(self.guard("Edit", {"file_path": f, "old_string": "## Notes", "new_string": "## Notes\n- x"}))
        agent = dict(self.env, CLAUDECODE="1")
        r = self.ergon("set", "T-002", "touches=a.py,b.py", env=agent, check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("approved by inheritance", r.stderr)
        r = self.ergon("set", "T-002", "category=feature", env=agent, check=False)
        self.assertIn("approved by inheritance", r.stderr)
        self.assertIn("touches: [a.py]\n", self.task_file("T-002").read_text())
        # T-649: a human-approved task's category is signed with its brief, so past proposed an
        # agent's change to it is a re-plan, by hand or by `set`; a no-op relabel (empty -> feature) passes
        why = self.guard("Edit", {"file_path": str(self.task_file("T-001")), "old_string": "category:",
                                  "new_string": "category: chore"})
        self.assertIn("`category:` of a ready task is part of what a human approved", why or "")
        self.assertIsNone(self.guard("Edit", {"file_path": str(self.task_file("T-001")), "old_string": "category:",
                                              "new_string": "category: feature"}))
        r = self.ergon("set", "T-001", "category=chore", env=agent, check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("`category:` of a ready task is part of what a human approved", r.stderr)
        self.ergon("set", "T-001", "category=feature", env=agent)
        self.ergon("new", "task", "Third", "--tier", "sonnet")
        self.ergon("set", "T-003", "category=chore", env=agent)  # proposed: not yet approved, so not a re-plan
        self.assertIn("category: chore\n", self.task_file("T-003").read_text())


class TestAutoApproveReview(DispatchProject):
    """The reviewer sees the worker's FOUND lines and their categories (T-136)."""
    config = test_review.TestReview.config
    calls = test_review.TestReview.calls

    def setUp(self):
        super().setUp()
        self.seen = Path(self.tmp.name) / "seen.jsonl"
        self.env["FAKE_SEEN"] = str(self.seen)

    def test_review_prompt_lists_found_lines_and_categories(self):
        self.ergon("new", "task", "Reviewed", "--tier", "haiku")
        stamp(self.task_file("T-001"))
        self.env["FAKE_FOUND"] = "Fix X — y breaks\nTOUCHES: a.py\nDONE WHEN: ok\nCATEGORY: bugfix|New Y — z"
        self.ergon("dispatch", "--ids", "T-001")
        prompt = [c for c in self.calls() if c["agent"] == "REVIEW"][0]["prompt"]
        self.assertIn("The worker's FOUND lines", prompt)
        self.assertIn("- Fix X — y breaks\n  category: bugfix; tier: (the finder's); touches: a.py\n", prompt)
        self.assertIn("- New Y — z\n  category: (none: reads as feature); tier: (the finder's); touches: none declared\n",
                      prompt)
        self.assertIn("approved by inheritance", prompt)
        self.assertIn("hides security-sensitive work", prompt)
        self.assertEqual(self.status("T-002"), "ready")

    def test_review_prompt_shows_each_options_fact_fields(self):
        from ergon.found import parse_found
        from ergon.review import found_lines
        found = parse_found("FOUND: Cache it \u2014 slow\nCRUX: c\nOPTION-FIELD: Settled by: s\n"
                            "OPTION: minimal: lru \u2014 optimizes for a \u2014 gives up b \u2014 regret if r\n"
                            "OPTION-FIELD: Checked: ran x\nOPTION-FIELD: Touches: t.py\n"
                            "OPTION: defer: none \u2014 optimizes for a \u2014 gives up b \u2014 regret if r\n")
        self.assertIn("  crux: c\n    Settled by: s\n"
                      "  option: minimal: lru \u2014 optimizes for a \u2014 gives up b \u2014 regret if r\n"
                      "    Touches: t.py\n    Checked: ran x\n"
                      "  option: defer: none \u2014 optimizes for a \u2014 gives up b \u2014 regret if r\n\n",
                      found_lines(found))

    def test_review_prompt_without_found_lines_has_no_section(self):
        self.ergon("new", "task", "Reviewed", "--tier", "haiku")
        stamp(self.task_file("T-001"))
        self.ergon("dispatch")
        prompt = [c for c in self.calls() if c["agent"] == "REVIEW"][0]["prompt"]
        self.assertNotIn("FOUND lines", prompt)

    def test_a_vetoed_branch_files_its_follow_ups_proposed(self):
        self.ergon("new", "task", "Reviewed", "--tier", "haiku")
        stamp(self.task_file("T-001"))
        self.env.update(FAKE_FOUND="Add a login page — z\nTOUCHES: web/login.py\nCATEGORY: bugfix",
                        FAKE_REVIEW="REVIEW: fail — the bugfix follow-up is a feature")
        self.ergon("dispatch")
        self.assertEqual(self.status("T-001"), "blocked")
        self.assertEqual(self.status("T-002"), "proposed")


class TestCloseFinishesEpicUnderLock(DispatchProject):
    """T-508: close runs epic_complete and finish_epic inside state_lock, like accept and dispatch's scan."""

    DRIVER = textwrap.dedent('''
        import errno, fcntl, sys
        sys.path.insert(0, sys.argv[1])
        sys.argv = ["ergon"] + sys.argv[2:]
        from ergon import cli, config, gitops
        real = gitops.finish_epic
        def spy(eid):
            with open(config.LOCK, "w") as f:
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    held = False
                except OSError as e:
                    held = e.errno in (errno.EAGAIN, errno.EACCES)
            print("LOCK-HELD-DURING-FINISH" if held else "LOCK-FREE-DURING-FINISH")
            return real(eid)
        gitops.finish_epic = spy
        cli.main()
    ''')

    def test_closing_the_last_task_finishes_the_epic_with_the_lock_held(self):
        self.env["ERGON_ASK_STDIN"] = "1"
        self.ergon("new", "epic", "Big thing")
        approve_epic(self)
        self.ergon("new", "task", "Only", "--tier", "sonnet", "--epic", "E-001", "--touches", "q.py")
        stamp(self.task_file("T-001"))
        r = sh(sys.executable, "-c", self.DRIVER, str(ERGON.parent), "close", "T-001", "--as", "dropped",
               "--reason", "moot", cwd=self.root, env=self.env, inp="y\n")
        self.assertIn("LOCK-HELD-DURING-FINISH", r.stdout, r.stdout + r.stderr)
        self.assertEqual(self.status("T-001"), "dropped")
        epic = next((self.root / ".ergon/tasks/epics").glob("E-001-*"))
        self.assertIn("status: done", (epic / "EPIC.md").read_text())


# T-514: runs ergon with gates.ask wrapped, so that once the human has answered the first prompt
# containing argv[3] (human_gate's "[y/N]"; T-553: review -i's "reason: "), each edit in argv[2] (JSON
# [[path, old, new]]: replace old's first match by new, or append new when old is null) is made to the
# task files, as another writer (dispatch's prep running fill, grade and tag; a `set`; a hand edit)
# would make it while the human reads the prompt, before the command takes the lock.
MEANWHILE = textwrap.dedent('''
    import json, sys
    from pathlib import Path
    sys.path.insert(0, sys.argv[1])
    edits, after = json.loads(sys.argv[2]), sys.argv[3]
    sys.argv = ["ergon"] + sys.argv[4:]
    from ergon import cli, gates
    real = gates.ask  # human_gate asks through it too
    def ask(prompt):
        answer = real(prompt)
        if after in prompt:
            for path, old, new in edits:
                text = Path(path).read_text()
                assert old is None or old in text, (old, text)
                Path(path).write_text(text + new if old is None else text.replace(old, new, 1))
            edits.clear()  # once
        return answer
    gates.ask = ask
    cli.main()
''')
PREP_FIELD = ("\nstatus: ", "\ncod: 42\nstatus: ")  # a field fill or grade writes, outside the brief digest
PREP_NOTE = "\n- 2026-12-04 prep: written while the human read the prompt\n"


def meanwhile(test, edits, *args, check=True, inp="y\n", after="[y/N]"):
    """test's `ergon *args`, answering `inp`, with `edits` [(path, old, new)] made just after the
    first prompt containing `after`."""
    plan = json.dumps([[str(p), old, new] for p, old, new in edits])
    return sh(sys.executable, "-c", MEANWHILE, str(ERGON.parent), plan, after, *args, cwd=test.root, env=test.env,
              inp=inp, check=check)


class TestWriteBackUnderLock(Project):
    """T-514: approve and close read each target again under the state lock and write onto that
    copy, so what another writer wrote to its file while the human read the prompt stays. One whose
    status changed meanwhile, or (approve) whose brief did, is left out, as approve's sync check does."""

    def setUp(self):
        super().setUp()
        self.env["ERGON_ASK_STDIN"] = "1"
        for title in ("One", "Two", "Three"):
            self.ergon("new", "task", title, "--tier", "haiku")

    def test_approve_keeps_fields_and_notes_written_meanwhile(self):
        f = self.task_file("T-001")
        r = meanwhile(self, [(f, *PREP_FIELD), (f, None, PREP_NOTE)], "approve", "T-001")
        self.assertIn("approved 1", r.stdout, r.stdout + r.stderr)
        text = f.read_text()
        self.assertEqual(self.status("T-001"), "ready")
        self.assertRegex(text, r"\napproved: \S+.* \d{4}-\d\d-\d\d\n")
        self.assertIn("\ncod: 42\n", text)
        self.assertIn(PREP_NOTE.strip(), text)

    def test_approve_leaves_out_a_task_whose_brief_or_status_changed_meanwhile(self):
        one, two, three = (self.task_file(t) for t in ("T-001", "T-002", "T-003"))
        r = meanwhile(self, [(one, "## What\n", "## What\nRewritten meanwhile.\n"),
                             (two, "\nstatus: proposed\n", "\nstatus: dropped\n"),
                             (three, None, PREP_NOTE)], "approve", "T-001", "T-002", "T-003")
        self.assertIn("left out, changed since you were shown it: T-001 (its brief changed), T-002 (now dropped)",
                      r.stdout)
        self.assertIn("approved 1", r.stdout)
        self.assertEqual([self.status(t) for t in ("T-001", "T-002", "T-003")], ["proposed", "dropped", "ready"])
        self.assertIn("Rewritten meanwhile.", one.read_text())
        self.assertNotRegex(one.read_text(), r"\napproved: \S")
        self.assertIn(PREP_NOTE.strip(), three.read_text())
        rows = [x["task"] for x in history(self.root) if x["event"] == "approved"]
        self.assertEqual(rows, ["T-003"])

    def test_approve_refuses_when_every_target_changed_meanwhile(self):
        f = self.task_file("T-001")
        r = meanwhile(self, [(f, "## What\n", "## What\nRewritten meanwhile.\n")], "approve", "T-001", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("nothing left to approve", r.stderr)
        self.assertEqual(self.status("T-001"), "proposed")
        self.assertIn("Rewritten meanwhile.", f.read_text())
        self.assertFalse([x for x in history(self.root) if x["event"] == "approved"])

    def test_close_keeps_fields_and_notes_written_meanwhile(self):
        f = self.task_file("T-001")
        stamp(f)
        r = meanwhile(self, [(f, *PREP_FIELD), (f, None, PREP_NOTE)],
                      "close", "T-001", "--as", "dropped", "--reason", "moot")
        self.assertIn("closed 1", r.stdout, r.stdout + r.stderr)
        text = f.read_text()
        self.assertEqual(self.status("T-001"), "dropped")
        self.assertIn("\ncod: 42\n", text)
        self.assertIn(PREP_NOTE.strip(), text)
        self.assertRegex(text, r"\nClosed \d{4}-\d\d-\d\d as dropped: moot\n")

    def test_close_leaves_out_a_task_whose_status_changed_meanwhile(self):
        one, two = self.task_file("T-001"), self.task_file("T-002")
        stamp(one)
        stamp(two)
        # dispatch landed T-001 while the human read the prompt; T-002's prep wrote a note
        # (T-541: and its Notes, written in the same window, stay)
        r = meanwhile(self, [(one, "\nstatus: ready\n", "\nstatus: done\n"), (one, None, PREP_NOTE),
                             (two, None, PREP_NOTE)],
                      "close", "T-001", "T-002", "--as", "dropped", "--reason", "moot")
        self.assertIn(PREP_NOTE.strip(), one.read_text())
        self.assertIn("left out, changed since you were shown it: T-001 (now done)", r.stdout)
        self.assertIn("closed 1", r.stdout)
        self.assertEqual([self.status("T-001"), self.status("T-002")], ["done", "dropped"])
        self.assertNotIn("Closed ", one.read_text())
        self.assertIn(PREP_NOTE.strip(), two.read_text())
        self.assertEqual([x["task"] for x in history(self.root) if x["event"] == "closed"], ["T-002"])

    def test_reject_keeps_fields_and_notes_written_meanwhile(self):
        """T-553: reject writes onto each file as it reads under the lock: a dropped proposed task and
        one sent back from review keep what was written to them while the human read the prompt."""
        one, two = self.task_file("T-001"), self.task_file("T-002")
        stamp(two)
        two.write_text(two.read_text().replace("\nstatus: ready\n", "\nstatus: review\n"))
        r = meanwhile(self, [(f, *PREP_FIELD) for f in (one, two)] + [(f, None, PREP_NOTE) for f in (one, two)],
                      "reject", "T-001", "T-002", "--reason", "not this way")
        self.assertIn("dropped 1, sent 1 back to ready", r.stdout, r.stdout + r.stderr)
        self.assertEqual([self.status("T-001"), self.status("T-002")], ["dropped", "ready"])
        for f in (one, two):
            self.assertIn("\ncod: 42\n", f.read_text())
            self.assertIn(PREP_NOTE.strip(), f.read_text())
        self.assertRegex(one.read_text(), r"\nRejected \d{4}-\d\d-\d\d: not this way\n")
        self.assertIn("review: rejected by Tester: not this way", two.read_text())

    def test_reject_leaves_out_a_task_whose_status_changed_meanwhile(self):
        one, two = self.task_file("T-001"), self.task_file("T-002")
        # T-001 was approved (a `set`, another terminal) while the human read the prompt
        r = meanwhile(self, [(one, "\nstatus: proposed\n", "\nstatus: ready\n"), (two, None, PREP_NOTE)],
                      "reject", "T-001", "T-002", "--reason", "no")
        self.assertIn("left out, changed since you were shown it: T-001 (now ready)", r.stdout)
        self.assertIn("dropped 1", r.stdout)
        self.assertEqual([self.status("T-001"), self.status("T-002")], ["ready", "dropped"])
        self.assertNotIn("Rejected ", one.read_text())
        self.assertIn(PREP_NOTE.strip(), two.read_text())
        self.assertEqual([x["task"] for x in history(self.root) if x["event"] == "rejected"], ["T-002"])

    def test_reject_saves_no_incident_for_a_send_back_left_out(self):
        """T-572: the rejected diff is kept under the lock, after the re-read: a review task whose status
        moved meanwhile is left out and gets no `incident` row; the one sent back does."""
        one, two = self.task_file("T-001"), self.task_file("T-002")
        for f in (one, two):
            stamp(f)
            f.write_text(re.sub(r"\nstatus: \w+\n", "\nstatus: review\n", f.read_text(), count=1))
        for tid in ("T-001", "T-002"):
            sh("git", "checkout", "-q", "-b", f"task/{tid}", cwd=self.root)
            (self.root / f"{tid}.txt").write_text("x\n")
            sh("git", "add", f"{tid}.txt", cwd=self.root)
            sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", tid, cwd=self.root)
            sh("git", "checkout", "-q", "-", cwd=self.root)
        r = meanwhile(self, [(one, "\nstatus: review\n", "\nstatus: ready\n")],
                      "reject", "T-001", "T-002", "--reason", "no")
        self.assertIn("left out, changed since you were shown it: T-001 (now ready)", r.stdout, r.stdout + r.stderr)
        self.assertEqual([x["task"] for x in history(self.root) if x["event"] == "incident"], ["T-002"])
        self.assertEqual([x["task"] for x in history(self.root) if x["event"] == "rejected"], ["T-002"])

    def test_review_i_reject_writes_onto_the_file_as_it_reads_after_the_reason(self):
        """T-553: review -i's reject does the same once the reason is given; a task whose status moved
        meanwhile is left as its file says, and the walk goes on."""
        one, two = self.task_file("T-001"), self.task_file("T-002")
        r = meanwhile(self, [(one, *PREP_FIELD), (one, None, PREP_NOTE)], "review", "-i",
                      inp="r\nnot now\nq\n", after="reason: ", check=False)
        self.assertEqual(self.status("T-001"), "dropped", r.stdout + r.stderr)
        self.assertIn("\ncod: 42\n", one.read_text())
        self.assertIn(PREP_NOTE.strip(), one.read_text())
        self.assertRegex(one.read_text(), r"\nRejected \d{4}-\d\d-\d\d: not now\n")
        r = meanwhile(self, [(two, "\nstatus: proposed\n", "\nstatus: ready\n")], "review", "-i",
                      inp="r\nnot now\nq\n", after="reason: ", check=False)
        self.assertIn("left out, changed since you were shown it: T-002 (now ready)", r.stdout, r.stdout + r.stderr)
        self.assertIn("nothing left to reject", r.stdout)
        self.assertIn("T-003", r.stdout)  # it went on to the next one
        self.assertEqual(self.status("T-002"), "ready")
        self.assertNotIn("Rejected ", two.read_text())
        self.assertEqual([x["task"] for x in history(self.root) if x["event"] == "rejected"], ["T-001"])

    def test_review_i_reject_of_an_epic_brief_keeps_its_notes_written_meanwhile(self):
        self.ergon("new", "epic", "Unwanted")
        epic = next((self.root / ".ergon/tasks" / "epics").glob("E-001-*")) / "EPIC.md"
        r = meanwhile(self, [(epic, None, PREP_NOTE)], "review", "-i", "--epic", "E-001",
                      inp="r\nnot now\nq\n", after="reason: ", check=False)
        text = epic.read_text()
        self.assertIn("\nstatus: dropped\n", text, r.stdout + r.stderr)
        self.assertIn(PREP_NOTE.strip(), text)
        self.assertRegex(text, r"\nRejected \d{4}-\d\d-\d\d: not now\n")


def claude_code_reads(r):
    """What Claude Code makes of a PreToolUse hook's result (its hooks reference): exit 2 refuses the
    call; exit 0 refuses it if stdout is a JSON deny and runs it otherwise; any other status is a
    non-blocking error, and the call runs."""
    if r.returncode == 2:
        return "deny"
    if r.returncode == 0 and r.stdout.strip():
        try:
            return json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"]
        except (ValueError, KeyError, TypeError):
            return "allow"
    return "allow"


class TestGuardFailsClosed(Project):
    """T-521: Claude Code runs a call whose PreToolUse hook exits with anything but 0 or 2, so a guard
    whose process was killed (RansomWhere's kill, T-503) or crashed let a refused call through. The
    dispatched guards' command (worker.fail_closed) turns that death into exit 2: worker and
    read-only alike."""

    # Stands in for `python3` on PATH: the real interpreter running the real guard, which dies as
    # $GUARD_DEATH says the moment it writes its history row (where RansomWhere killed it): "kill"
    # (SIGKILL) or "crash" (exit 1, past every except). Unset, the guard runs as it is.
    DIE = textwrap.dedent('''\
        import os, runpy, signal, sys
        sys.argv = sys.argv[1:]  # what follows is `python3`'s own argv: the ergon package folder, then its args
        sys.path.insert(0, ROOT)
        from ergon import history
        record = history.record
        def die(*args, **kw):
            death = os.environ.get("GUARD_DEATH")
            if death == "kill":
                os.kill(os.getpid(), signal.SIGKILL)
            if death == "crash":
                os._exit(1)
            return record(*args, **kw)
        history.record = die
        runpy.run_path(sys.argv[0], run_name="__main__")
        ''')

    def setUp(self):
        super().setUp()
        bin_ = Path(self.tmp.name) / "bin"
        bin_.mkdir()
        (bin_ / "die.py").write_text(f"ROOT = {str(ERGON.parent)!r}\n" + self.DIE)
        shim = bin_ / "python3"
        shim.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(bin_ / "die.py"))} "$@"\n')
        shim.chmod(0o755)
        self.env["PATH"] = f"{bin_}:{self.env['PATH']}"

    def hook_command(self, read_only):
        code = (f"import sys; sys.path.insert(0, {str(ERGON.parent)!r}); from ergon import config, worker; "
                f"config.configure({str(self.root)!r}); print(worker.worker_settings(read_only={read_only}))")
        hooks = json.loads(sh(sys.executable, "-c", code, cwd=self.root, env=self.env).stdout)["hooks"]
        return hooks["PreToolUse"][0]["hooks"][0]["command"]

    def run_hook(self, cmd, tool, tool_input, death=None):
        """cmd run as Claude Code runs a hook: through a shell, the call's payload on stdin."""
        env = dict(self.env, GUARD_DEATH=death or "")
        event = json.dumps({"tool_name": tool, "tool_input": tool_input, "cwd": str(self.root)})
        return subprocess.run(cmd, shell=True, cwd=self.root, env=env, input=event, capture_output=True,
                              text=True, timeout=60)

    def test_a_guard_killed_or_crashed_mid_run_refuses_the_call(self):
        refused = {True: ("Write", {"file_path": str(self.root / "README.md"), "content": "x\n"}),
                   False: ("Bash", {"command": "ergon approve T-001"})}
        allowed = {True: ("Read", {"file_path": str(self.root / "README.md")}),
                   False: ("Bash", {"command": "ls"})}
        for read_only in (True, False):
            cmd = self.hook_command(read_only)
            with self.subTest(read_only=read_only):
                # alive, it judges as before: its own refusal (JSON on stdout, exit 0), and silence for a call it allows
                r = self.run_hook(cmd, *refused[read_only])
                self.assertEqual((r.returncode, claude_code_reads(r)), (0, "deny"), r.stderr)
                self.assertIn("ergon guard: ", r.stdout)
                self.assertNotIn("guard process ended", r.stderr)
                for death in (None, "kill"):  # an allowed call writes no history row, so it never reaches the death
                    r = self.run_hook(cmd, *allowed[read_only], death)
                    self.assertEqual((r.returncode, r.stdout, claude_code_reads(r)), (0, "", "allow"), r.stderr)
                for death, status in (("kill", 137), ("crash", 1)):
                    # the bare command, as worker_settings wrote it before T-521: Claude Code would run the call
                    bare = self.run_hook(cmd.split(" || ")[0], *refused[read_only], death)
                    self.assertNotIn(bare.returncode, (0, 2))
                    self.assertEqual(claude_code_reads(bare), "allow")
                    # wrapped, the same death refuses it, with the reason on stderr where Claude Code reads it
                    r = self.run_hook(cmd, *refused[read_only], death)
                    self.assertEqual((r.returncode, claude_code_reads(r)), (2, "deny"), r.stdout + r.stderr)
                    self.assertIn(f"ergon guard: the guard process ended with status {status} (killed or crashed)",
                                  r.stderr)


class TestReadOnlySandbox(Project):
    """T-883: a read-only agent's --settings add Claude Code's sandbox to its guard, so a write the
    guard misses still fails. `tests/sandbox_check.py --read-only` runs a real session under it."""

    def settings(self, companion):
        code = (f"import sys; sys.path.insert(0, {str(ERGON.parent)!r}); from ergon import config, worker; "
                f"config.configure({str(self.root)!r}); config.COMPANIONS = [{{'name': 'pub', 'path': {str(companion)!r}}}]; "
                f"print(worker.worker_settings(read_only=True))")
        return json.loads(sh(sys.executable, "-c", code, cwd=self.root, env=self.env).stdout)

    def test_read_only_agents_get_a_closed_sandbox(self):
        pub = Path(self.tmp.name).resolve() / "pub"
        git_init(pub)
        s = self.settings(pub)
        # the guard stays: it sees every tool call, Read, Grep and Glob included
        self.assertIn("--read-only", s["hooks"]["PreToolUse"][0]["hooks"][0]["command"])
        box = s["sandbox"]
        # on, and it fails closed: no sandbox, no session, and no retry outside it. No command is
        # exempt, so `ergon set` and `ergon new` stay sandboxed. Sandboxed Bash is not approved on
        # its own: the agent's allow list still decides
        self.assertEqual({k: box[k] for k in ("enabled", "failIfUnavailable", "allowUnsandboxedCommands",
                                              "excludedCommands", "autoAllowBashIfSandboxed")},
                         {"enabled": True, "failIfUnavailable": True, "allowUnsandboxedCommands": False,
                          "excludedCommands": [], "autoAllowBashIfSandboxed": False})
        fs = box["filesystem"]
        self.assertEqual(fs["allowWrite"], [])
        root = self.root.resolve()
        # writes: the main checkout (the cwd of every read-only agent is in it), the state, the
        # companion checkout and both Git directories
        self.assertEqual(fs["denyWrite"], [str(root), str(root / ".ergon/tasks"), str(pub), str(root / ".git"), str(pub / ".git")])
        for p in (root, root / ".ergon/tasks" / "items", root / ".ergon" / "worktrees" / "T-001", root / ".git" / "refs",
                  pub / "src", pub / ".git" / "refs"):
            self.assertTrue(any(p == Path(d) or Path(d) in p.parents for d in fs["denyWrite"]), p)
        # reads: the same credentials a worker's shell can't read
        self.assertEqual(fs["denyRead"], ["~/.ssh", "~/.aws", "~/.gnupg", "~/.netrc", "~/.git-credentials",
                                          "~/.config/gh", "~/.npmrc", "~/.pypirc", "~/.cargo/credentials",
                                          "~/.cargo/credentials.toml"])
        # network: none, not even loopback
        self.assertEqual(box["network"], {"allowedDomains": [], "allowLocalBinding": False})


class TestGuardKeepsAgentEnv(Project):
    """T-528: ergon's agent-shell refusals (un-parking a limited task, an inherited approval's category /
    touches, a re-plan off a task branch, an agent's feature without options) see only CLAUDECODE /
    AI_AGENT (in_agent_shell). So the guard refuses a command that clears or un-exports them, whatever
    it runs, and a human-only verb piped into a shell, which an env clear in front would let through."""

    ENV_MSG = "don't change CLAUDECODE / AI_AGENT"

    def test_clearing_or_unexporting_the_agent_variables_is_refused(self):
        refused = ["env -i PATH=/usr/bin:/bin ergon set T-1 status=ready",
                   "env - PATH=/usr/bin:/bin ergon set T-1 status=ready",
                   "env --ignore-environment ergon set T-1 status=ready", "exec -c ergon set T-1 status=ready",
                   "export -n CLAUDECODE; ergon set T-1 status=ready",
                   "declare +x CLAUDECODE; ergon set T-1 status=ready",
                   # around another program too: `make` may run ergon itself
                   "env -i PATH=/usr/bin:/bin make test", "env - make", "env --ignore-environment make", "exec -c make",
                   "export -n AI_AGENT; make", "declare +x AI_AGENT; make"]
        for cmd in refused:
            with self.subTest(cmd=cmd):
                self.assertIn(self.ENV_MSG, self.guard("Bash", {"command": cmd}) or "")
        for cmd in ["env FOO=1 ergon list", "env -u FOO cmd", "export -n FOO"]:
            with self.subTest(cmd=cmd):
                self.assertIsNone(self.guard("Bash", {"command": cmd}))

    def test_a_human_verb_piped_into_a_shell_is_refused(self):
        for cmd in ["echo 'ergon approve T-1' | sh", "echo 'ergon approve T-1' | bash",
                    "echo 'ergon approve T-1' | zsh", "echo 'ergon approve T-1' | sh -s",
                    "printf 'ergon approve T-1\\n' | sh",
                    "env -i PATH=/usr/bin:/bin sh -c 'echo ok' && echo 'ergon approve T-1' | bash"]:
            with self.subTest(cmd=cmd):
                self.assertIn("human-only", self.guard("Bash", {"command": cmd}) or "")
        # the verb as data: no shell reads it
        for cmd in ["echo 'ergon approve T-1'", "echo 'ergon approve' | cat", "echo 'ergon approve T-1' | grep x | wc -l"]:
            with self.subTest(cmd=cmd):
                self.assertIsNone(self.guard("Bash", {"command": cmd}))
        # Unquoted, `echo ergon approve` is refused with or without a pipe, by the older rule that an
        # `ergon` word ahead of the verb is a call wherever it sits (T-044): `$(echo ergon approve) T-1` runs it.
        from ergon.gates import human_cmd
        self.assertTrue(human_cmd("echo ergon approve | cat"))
        self.assertTrue(human_cmd("$(echo ergon approve) T-1"))

    def test_more_forms_of_each(self):
        """Without the hook, for speed: the forms around the brief's own (option clusters, wrappers, strings run
        as code, pipelines through groups and blocks, variables), and the near misses."""
        from ergon.gates import agent_env_reason, human_cmd
        for cmd in ["env -vi make", "env -u FOO -i make", "env -uFOO -i make", "env -C /tmp -i make",
                    "env -S '-i make'", "env --ignore-env make", "/usr/bin/env -i make", "sudo env -i make",
                    "xargs env -i make", "find . -exec env -i make {} +", "x=$(env -i printenv)",
                    "exec -lc make", "exec -a name -c make", "command exec -c make", "typeset +x CLAUDECODE",
                    "local +x AI_AGENT", "export -n FOO CLAUDECODE", "bash -c 'env -i make'",
                    "bash <<'EOF'\nenv -i make\nEOF", "echo 'env -i ergon set T-1 status=ready' | sh",
                    "env -i 'unterminated"]:
            with self.subTest(cmd=cmd):
                self.assertIsNotNone(agent_env_reason(cmd))
        for cmd in ["env", "env FOO=1 grep -i x f", "env -u FOO -- cmd -i", "printenv -i", "exec make",
                    "kubectl exec -c box pod -- ls", "docker exec -it box sh",
                    "exec -a name make", "export CLAUDECODE", "declare -x AI_AGENT", "grep -n 'env -i' f",
                    "git commit -m 'refuse env -i and exec -c'", "cat <<'EOF'\nenv -i make\nEOF",
                    "echo 'env -i make' | cat"]:
            with self.subTest(cmd=cmd):
                self.assertIsNone(agent_env_reason(cmd))
        for cmd in ["printf 'true\\nergon approve T-1\\n' | sh", "echo 'ergon close T-1' |& bash",
                    "echo 'ergon accept T-1' | tr a a | sh", "echo 'ergon approve T-1' | sudo sh",
                    "echo 'ergon approve T-1' | env sh", "echo 'ergon review -i' | sh",
                    "echo 'ergon approve T-1' | (sh)", "echo 'ergon approve T-1' | (cd x && sh); ls",
                    "(echo 'ergon approve T-1') | sh", "ls; (echo 'ergon approve T-1') | sh",
                    "{ echo 'ergon approve T-1'; } | sh", "for i in 1; do echo 'ergon approve T-1'; done | sh",
                    "if true; then echo 'ergon approve T-1'; fi | bash",
                    "echo 'ergon approve T-1' | while read l; do sh -c \"$l\"; done",
                    "x=$(echo 'ergon approve T-1' | sh)", "P='ergon approve T-1'; echo \"$P\" | sh",
                    "S=sh; echo 'ergon approve T-1' | $S", "echo 'ergon approve T-1' | python3",
                    "echo 'ergon approve T-1' | ssh host"]:
            with self.subTest(cmd=cmd):
                self.assertTrue(human_cmd(cmd))
        for cmd in ["grep -n 'ergon approve' README.md | head", "ls | sh", "cat f | sh", "echo hi | sh; grep 'ergon approve' f",
                    "echo 'ergon approve' > f; cat f | sort", "for x in 1 2; do echo 'ergon close' | cat; done"]:
            with self.subTest(cmd=cmd):
                self.assertFalse(human_cmd(cmd))


class TestTaskFileShellWrites(Project):
    """T-529: the guard's rule against shell writes to task files (SHELL_WRITE and a path TASK_DIR_IN_CMD
    matches) caught `>` but not `1>` / `&>`, missed writers such as dd, sort -o, patch and node -e, and
    missed a bulk edit that names only the state folder. Without [signing] or [shared] a hand-written
    `approved:` counts, so this rule and the Edit rule are what keep an agent from writing one."""

    MSG = "don't write task files from the shell"
    F = ".ergon/tasks/items/T-1-x.md"

    def reason(self, cmd):
        from ergon import config as _config
        from ergon import gates as _gates
        _config.configure(self.root)
        return _gates.guard_reason("Bash", {"command": cmd}, cwd=str(self.root)) or ""

    def assert_refused(self, cmds):
        for cmd in cmds:
            with self.subTest(cmd=cmd):
                self.assertIn(self.MSG, self.reason(cmd))

    def test_stdout_redirects_after_an_fd_are_refused(self):
        F = self.F
        self.assert_refused([f"cat new.md 1> {F}", f"cat new.md &> {F}", f"cat new.md 1>{F}", f"cat new.md 1>> {F}",
                             f"cat new.md &>> {F}", f"echo x 1>| {F}", f"echo x 2> {F}", f"echo x2>{F}",
                             f"echo x >& {F}", f"exec 3<>{F}", f"bash -c 'cat x 1> {F}'",
                             f"cd .ergon/tasks/items && cat x 1> T-1-x.md"])

    def test_sed_in_place_in_any_spelling_is_refused_and_reads_pass(self):
        F = self.F
        self.assert_refused([f"sed -Ei 's/a/b/' {F}", f"sed -e 's/a/b/' -i {F}",
                             f"sed --in-place 's/a/b/' {F}", f"sed --in-place=.bak 's/a/b/' {F}",
                             f"sed -i 's/a/b/' {F}"])
        for cmd in (f"sed -n 1p {F}", f"sed -E 's/a/b/' {F}", f"sed -n '/-i/p' {F}"):
            with self.subTest(cmd=cmd):
                self.assertNotIn(self.MSG, self.reason(cmd))

    def test_sed_in_place_after_a_quoted_script_with_separators_is_refused(self):
        """T-629: `;`, `&` or `|` inside a quoted or escaped script doesn't end the sed command."""
        F = self.F
        self.assert_refused([f"sed -e 's/a/b/;s/c/d/' -i {F}", f"sed 's|a|b|' -i {F}", f'sed "s|a|b|" -i {F}',
                             f"sed 's/a/&/' --in-place {F}", f"sed s\\|a\\|b\\| -i {F}",
                             f'sed "s/\\"/;/" -i {F}', f"'sed' 's|a|b|' -i {F}",
                             f"bash -c \"sed 's|a|b|' -i {F}\"", f'"sed" -i s/a/b/ {F}'])
        for cmd in (f"sed -n 1p {F}; grep -i x other.txt", f"sed -n '/a;b/p' {F}; grep -i x other.txt",
                    f"sed 's|a|b|' {F} | grep -i x", f'sed "s/a/;/" {F} && ls -i'):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.reason(cmd), "")

    def test_other_writers_after_quoted_separators_are_refused(self):
        """T-632: as T-629 for sed, `;`, `&` or `|` in quoted or escaped text doesn't end another writer's
        command."""
        F = self.F
        self.assert_refused([f"perl -e 's|a|b|' -i {F}", f"sort -t'|' g -o {F}", f"curl -H 'a;b' -o {F} u",
                             f"dd if='a;b' of={F}", f"awk '{{a;b}}' -i inplace {F}",
                             f"wget --header 'a;b' -O {F} u", "wget --header 'a&b' -P .ergon/tasks/items u",
                             f'curl -H "a;b" --output {F} u', f"sort -t\\| g -o {F}",
                             f"node -r 'a;b' -e x {F}", f"bun -r 'a|b' --eval x {F}", f"php -d 'a;b' -r x {F}",
                             f"deno -L 'a;b' eval x {F}", f"ruby -I 'a;b' -e x {F}",
                             f"bash -c \"curl -H 'a;b' -o {F} u\""])

    def test_reads_before_an_unrelated_i_or_o_command_stay_allowed(self):
        """T-632: an unquoted `;` or `|` still ends the writer's command, after quoted text too."""
        F = self.F
        for cmd in [f"perl -ne 'print' {F}; grep -i x g", f"sort -t'|' {F} | grep -o x",
                    f"sort {F}; grep -o x g", f"curl -H 'a;b' u | diff - {F}; ls -o",
                    f"dd if='a;b' | grep of= {F}", f"awk '{{a;b}}' {F}; grep inplace g",
                    f"wget -qO- --header 'a;b' u | grep -o x - {F}", f"grep 'sort' {F}; ls -o",
                    f'grep "curl" {F} | grep -o x', f"ruby s.rb 'a;b' {F}; ls -e"]:
            with self.subTest(cmd=cmd):
                self.assertEqual(self.reason(cmd), "")

    def test_tar_uniq_and_git_apply_with_quoted_separators_or_spaces_are_refused(self):
        """T-635: quoted text holding a separator or a space stays one word of tar, uniq and git."""
        F = self.F
        self.assert_refused([f"tar -f 'a;b.tar' --extract -C .ergon/tasks/items", f"tar -f 'a|b.tar' -x {F}",
                             f'tar -f "a&b.tar" --get {F}', f"'tar' -f 'a;b' -x {F}",
                             f"uniq 'a;b' {F}", f'uniq "a|b" {F}', f"uniq a\\;b {F}", f"uniq -f '1' 'a&b' {F}",
                             f"uniq in '.ergon/tasks/items/a;b.md'", f"bash -c \"uniq 'a;b' {F}\"",
                             "git -c 'a.b=c d' apply --directory=.ergon/tasks/items p",
                             'git -c "a.b=c;d" am --directory=.ergon/tasks/items p',
                             "git -c a.b='c d' -c 'e.f=g|h' apply --directory=.ergon/tasks/items p"])

    def test_tar_uniq_and_git_reads_before_an_unrelated_command_stay_allowed(self):
        """T-635: an unquoted separator still ends the command, after quoted text too."""
        F = self.F
        for cmd in [f"tar -tf 'a;b.tar'; ls -r {F}", f"tar -f 'a;b.tar' --list | diff - {F}; ls -u",
                    f"ls 'a.tar' -r {F}", f"uniq 'a;b'; cat {F}", f"uniq -c 'a|b' | diff - {F}",
                    f"uniq 'a;b' 2>/dev/null && cat {F}", f"git -c 'a.b=c d' log {F}; echo apply",
                    f"git -c 'a.b=c;d' diff {F} | grep am"]:
            with self.subTest(cmd=cmd):
                self.assertEqual(self.reason(cmd), "")

    def test_writers_missing_from_the_list_are_refused(self):
        F = self.F
        self.assert_refused([f"dd if=new.md of={F}", f"sort -o {F} new.md", f"sort new.md -uo {F}",
                             f"sort --output={F} new.md", f"rsync new.md {F}", f"ln -sf /tmp/new.md {F}",
                             f"curl -o {F} http://x", f"curl -sSLo {F} http://x", f"curl -O --output-dir .ergon/tasks/items http://x",
                             f"patch {F} < p.diff", "sudo patch -p0 -d .ergon/tasks < p.diff",
                             "git apply --directory=.ergon/tasks/items p.diff",
                             "git am --directory=.ergon/tasks/items p.mbox", f"ed {F} < script", f"ed -s {F} <<< w",
                             f"ex -sc 'wq' {F}", f"vim -es -c 'wq' {F}", f"vi -c wq {F}", f"nvim --headless -c wq {F}",
                             f"awk -i inplace '{{print}}' {F}", f"gawk --include=inplace 1 {F}", f"ruby -i -pe 'x' {F}",
                             f"ruby -pi -e 'x' {F}", f"perl -p -i -e 's/a/b/' {F}",
                             f"node -e 'require(\"fs\").writeFileSync(\"{F}\", \"x\")'", f"node --eval 'x' {F}",
                             f"node -pe 'x' {F}"])

    def test_wget_uniq_and_inline_code_are_refused(self):
        """T-568: wget's output options, uniq's OUTPUT operand, and inline code to ruby -e, php -r, deno eval
        and bun -e, as python -c is refused."""
        F = self.F
        self.assert_refused([f"wget -O {F} http://x", f"wget -qO {F} http://x",f"wget --output-document={F} http://x",
                             "wget -P .ergon/tasks/items http://x/T-1-x.md", "wget -nv --directory-prefix=.ergon/tasks/items http://x",
                             f"wget -o {F} http://x", f"wget -qO- -a {F} http://x",
                             f"uniq new.md {F}", f"uniq -c new.md {F}", f"uniq -f 2 new.md {F}", f"uniq new.md -u {F}",
                             f"uniq - {F} < new.md", f"uniq --skip-fields 1 new.md {F}",
                             f"ruby -e 'File.write(\"{F}\", \"x\")'", f"ruby -rjson -e 'File.delete(\"{F}\")'",
                             f"ruby3.3 -w -e 'x' {F}", f"php -r 'file_put_contents(\"{F}\", \"x\");'",
                             f"php -n -r 'unlink(\"{F}\");'", f"php --run 'x' {F}",
                             f"deno eval 'Deno.writeTextFileSync(\"{F}\", \"x\")'", f"deno -q eval 'x' {F}",
                             f"bun -e 'Bun.write(\"{F}\", \"x\")'", f"bun --eval 'x' {F}",
                             f"cd .ergon/tasks/items && uniq new.md T-1-x.md", f"bash -c 'wget -O {F} http://x'"])

    def test_reads_near_the_new_writers_stay_allowed(self):
        """T-568: a filter over a task file (perl/ruby -n, uniq INPUT, wget to stdout) and text that only
        mentions a writer's name are reads."""
        F = self.F
        for cmd in [f"perl -ne 'print if /x/' {F}", f"cat {F}", f"ruby -ne 'puts $_' {F}", f"ruby -n -e 'puts $_' {F}",
                    f"ruby -lne 'puts $_' {F}", f"uniq {F}", f"uniq -c {F} | head", f"uniq -f 2 {F}",
                    f"uniq -c {F} 2>/dev/null", f"sort {F} | uniq -c | sort -rn", f"cut -d: -f1 {F} | sort | uniq -c",
                    f"wget -qO- http://x | diff - {F}", f"wget -O - http://x | diff - {F}",
                    f"wget --output-document=- http://x | diff - {F}", f"grep wget {F}", f"grep -n php {F}",
                    f"grep deno {F}", f"grep -c bun {F}", f"ruby script.rb {F}", f"php script.php {F}",
                    f"deno run x.ts {F}"]:
            with self.subTest(cmd=cmd):
                self.assertEqual(self.reason(cmd), "")

    def test_bulk_edits_that_name_only_the_state_folder_are_refused(self):
        self.assert_refused(["find .ergon/tasks -name 'T-1-*' -exec sed -i 's/a/b/' {} +",
                             "grep -rl 'status: proposed' .ergon/tasks | xargs sed -i 's/proposed/ready/'",
                             "find ./.ergon/tasks -name 'T-1*' -exec perl -pi -e 's/a/b/' {} +",
                             "grep -rl x .ergon/tasks/ | xargs -I{} sed -i 's/a/b/' {}", "rsync -a new/ .ergon/tasks/",
                             "cd .ergon/tasks && grep -rl x . | xargs sed -i 's/a/b/'", "cp -r new .ergon/tasks"])

    def test_bulk_edits_whose_walk_starts_above_the_state_folder_are_refused(self):
        """T-569: a find -exec / xargs into an in-place editor walking from the project root (or higher) reaches
        the task files without naming the state folder."""
        root = str(self.root)
        self.assert_refused(["find . -name 'T-1*' -exec sed -i 's/a/b/' {} +",
                             "grep -rl 'status: proposed' . | xargs sed -i 's/proposed/ready/'",
                             "find . -name 'T-1*' -exec perl -pi -e 's/a/b/' {} \\;",
                             "find ./ -type f -print0 | xargs -0 perl -i -pe 's/a/b/'",
                             "find -name 'T-1*' -exec sed -i 's/a/b/' {} +",
                             "grep -rl 'status: proposed' | xargs sed -i 's/a/b/'",
                             "grep -rl -e proposed | xargs sed -i 's/a/b/'",
                             "grep -R --include '*.md' -l x . | xargs sed --in-place 's/a/b/'",
                             "grep -rlm1 x . | xargs -I{} sed -Ei 's/a/b/' {}",
                             "rg -l proposed | xargs sed -i 's/a/b/'", "rg -l -g '*.md' proposed . | xargs sed -i 's/a/b/'",
                             "grep -rl x * | xargs sed -i 's/a/b/'", "find * -name '*.md' -exec sed -i 's/a/b/' {} +",
                             f"find {root} -name 'T-1*' -exec sed -i 's/a/b/' {{}} +", "find / -name 'T-1*' -exec sed -i 's/a/b/' {} +",
                             "find -L . -execdir sed -i 's/a/b/' {} +", "find . -okdir ruby -i -pe 'x' {} \\;",
                             "find . -name '*.awk' -exec gawk -i inplace 1 {} +", "sudo find . -exec sudo sed -i 's/a/b/' {} +",
                             "cd docs/guide && find ../.. -exec sed -i 's/a/b/' {} +", "cd src && grep -rl x .. | xargs sed -i 's/a/b/'",
                             "find . -name 'T-1*' -exec sh -c 'sed -i s/a/b/ \"$1\"' _ {} \\;",
                             "find . -print0 | xargs -0 -n1 bash -c 'sed -i s/a/b/ \"$0\"'",
                             "bash -c \"find . -name 'T-1*' -exec sed -i 's/a/b/' {} +\"",
                             "echo \"find . -exec sed -i 's/a/b/' {} +\" | sh", "find . | parallel sed -i 's/a/b/' {}"])

    def test_writes_reads_and_other_walks_near_the_project_root_stay_allowed(self):
        """T-569: a write to `.` that is no bulk edit, a recursive read of `.`, and a bulk edit walking another folder."""
        for cmd in ["cp x .", "mv build/x .", "grep -rn foo .", "grep -rl foo . | xargs grep -c bar",
                    "find . -name '*.md' | xargs grep -l x", "find . -name '*.md' -exec grep -l x {} +",
                    "find . -name '*.pyc' -exec rm {} +", "find src -name '*.py' -exec sed -i 's/a/b/' {} +",
                    "grep -rl x src | xargs sed -i 's/a/b/'", "grep -rl . src | xargs sed -i 's/a/b/'",
                    "grep -rl -e x src tests | xargs perl -pi -e 's/a/b/'", "rg -l x src | xargs sed -i 's/a/b/'",
                    "rg --files src | xargs sed -i 's/a/b/'", "find src/x -exec sed -i 's/a/b/' {} +",
                    "grep -rn foo . && sed -i 's/a/b/' src/x.py", "find . -name '*.md' | xargs sed -n 1p",
                    "find . -name '*.md' -exec perl -ne 'print' {} +", "grep -l x * | xargs sed -i 's/a/b/'",
                    "find src -name '*.py' -exec sh -c 'sed -i s/a/b/ \"$1\"' _ {} \\;",
                    "grep -rl x src | xargs -n1 bash -c 'sed -i s/a/b/ \"$0\"'"]:
            with self.subTest(cmd=cmd):
                self.assertNotIn(self.MSG, self.reason(cmd))

    def test_walks_feeding_an_editor_from_the_project_root_are_refused(self):
        """T-582: a walk from the project root that hands its files to an in-place editor through $(...),
        `...` or a pipe into a loop reaches every task file, as `| xargs sed -i` does."""
        self.assert_refused(["sed -i 's/a/b/' $(grep -rl x .)",
                             "grep -rl x . | while read f; do sed -i 's/a/b/' \"$f\"; done",
                             "sed -i 's/a/b/' \"$(grep -rl x .)\"", "sed -i 's/a/b/' `grep -rl x .`",
                             "perl -pi -e 's/a/b/' $(find . -name 'T-1*')", "sed -i s/a/b/ $(rg -l x)",
                             "sed -i s/a/b/ $(cd / && grep -rl x .)", "sed -i s/a/b/ $(grep -rl x . | sort)",
                             "grep -rl x . | sort | while read -r f; do sed -i 's/a/b/' \"$f\"; done",
                             "find . -name '*.md' | while IFS= read -r f; do perl -pi -e 's/a/b/' \"$f\"; done",
                             "{ grep -rl x .; } | while read f; do sed -i s/a/b/ \"$f\"; done",
                             "(grep -rl x .) | while read f; do sed -i s/a/b/ \"$f\"; done",
                             "grep -rl x . | until ! read f; do sed -i s/a/b/ \"$f\"; done",
                             "for f in $(grep -rl x .); do sed -i 's/a/b/' \"$f\"; done",
                             "bash -c 'sed -i s/a/b/ $(grep -rl x .)'",
                             "sh -c 'grep -rl x . | while read f; do sed -i s/a/b/ \"$f\"; done'"])

    def test_walks_beside_an_editor_they_do_not_feed_stay_allowed(self):
        """T-582: a walk of another folder feeding an editor, or a walk of `.` that feeds none."""
        for cmd in ["sed -i 's/a/b/' $(grep -rl x src)", "grep -rn foo . && sed -i 's/a/b/' src/x.py",
                    "grep -rl x src | while read f; do sed -i 's/a/b/' \"$f\"; done",
                    "for f in $(grep -rl x src); do sed -i 's/a/b/' \"$f\"; done",
                    "grep -rn foo .; cat list | while read f; do sed -i 's/a/b/' \"$f\"; done",
                    "grep -rl x . | while read f; do echo \"$f\"; done", "sed -n 1p $(grep -rl x .)",
                    "sed -i \"s/$(date +%Y)/x/\" src/x.py", "sed -i s/a/b/ $(cat list)",
                    "while grep -rq x .; do sed -i s/a/b/ src/x.py; done",
                    "for f in src/*.py; do sed -i s/a/b/ \"$f\"; done", "wc -l $(grep -rl x .)"]:
            with self.subTest(cmd=cmd):
                self.assertNotIn(self.MSG, self.reason(cmd))

    def test_loops_fed_by_a_redirect_from_a_walk_of_the_project_root_are_refused(self):
        """T-585: a process substitution or here-string on the loop's `done` hands the walk's files to the
        editor in its body, as a pipe into the loop does."""
        self.assert_refused(["while read f; do sed -i 's/a/b/' \"$f\"; done < <(grep -rl x .)",
                             "while read f; do sed -i 's/a/b/' \"$f\"; done <<< \"$(grep -rl x .)\"",
                             "while read f; do sed -i s/a/b/ \"$f\"; done <<< `grep -rl x .`",
                             "while read -r f; do perl -pi -e 's/a/b/' \"$f\"; done < <(find . -name '*.md')",
                             "while read f; do sed -i s/a/b/ \"$f\"; done < <(grep -rl x . | sort) | cat",
                             "while read f; do sed -i s/a/b/ \"$f\"; done < <(cat $(grep -rl x .))",
                             "until ! read f; do sed -i s/a/b/ \"$f\"; done 0< <(rg -l x)",
                             "if true; then while read f; do sed -i s/a/b/ \"$f\"; done < <(grep -rl x .); fi",
                             "bash -c 'while read f; do sed -i s/a/b/ \"$f\"; done < <(grep -rl x .)'"])

    def test_loops_fed_by_a_redirect_from_another_walk_stay_allowed(self):
        """T-585: a redirect feeding the loop from a walk of another folder, a loop that edits nothing, and a
        process substitution after the loop that feeds it nothing."""
        for cmd in ["while read f; do sed -i 's/a/b/' \"$f\"; done < <(grep -rl x src)",
                    "while read f; do sed -i 's/a/b/' \"$f\"; done <<< \"$(grep -rl x src)\"",
                    "while read f; do echo \"$f\"; done < <(grep -rl x .)",
                    "while read f; do sed -i s/a/b/ \"$f\"; done < <(grep -rl x src); echo $(find .)",
                    "while read f; do sed -i s/a/b/ \"$f\"; done < list; diff <(grep -rl x .) b"]:
            with self.subTest(cmd=cmd):
                self.assertNotIn(self.MSG, self.reason(cmd))

    def test_text_it_cannot_read_does_not_crash_the_guard(self):
        """T-569: a crash fails open in a human's session and skips the rules after this one, so a NUL (realpath
        raises on it) or text nested past Python's stack is read as text the guard can't split."""
        from unittest import mock
        from ergon import gates as _gates
        self.reason("ls")  # configures the project
        for cmd in ["find ./\0 -exec sed -i s/a/b/ {} +", "find ~\0x -exec sed -i s/a/b/ {} +"]:
            with self.subTest(cmd=cmd):
                self.assertIsNone(_gates.bulk_edit_reason(cmd, str(self.root)))
        with mock.patch.object(_gates, "_bulk_walks", side_effect=RecursionError):
            self.assertIsNone(_gates.bulk_edit_reason("find . -exec sed -i s/a/b/ {} +", str(self.root)))
        # Nested deep, but within the stack: still read, and refused.
        deep = "".join(f"sh <<E{i}\n" for i in range(400)) + "find . -exec sed -i s/a/b/ {} +\n" + \
            "".join(f"E{i}\n" for i in reversed(range(400)))
        self.assertIn(self.MSG, _gates.bulk_edit_reason(deep, str(self.root)) or "")

    def test_the_forms_refused_before_stay_refused(self):
        F = self.F
        self.assert_refused([f"echo x > {F}", f"echo x >> {F}", f"echo x >| {F}", f"echo x | tee {F}",
                             f"sed -i 's/a/b/' {F}", f"perl -i -pe 1 {F}", f"cp a {F}", f"mv a {F}", f"rm {F}",
                             f"truncate -s0 {F}", f"install a {F}", f"python3 -c 'open(\"{F}\", \"w\")'",
                             f"cat > {F} <<EOF\nx\nEOF", "cd .ergon/tasks && echo x > items/T-1-x.md",
                             "cd .ergon/tasks/items && sed -i 's/a/b/' T-1-x.md", "echo x > .ergon/tasks/epics/E-1-x/EPIC.md"])

    def test_reads_stay_allowed(self):
        F = self.F
        for cmd in ["ls 2>&1", "ls 2>/dev/null", "ls &>/dev/null", f"cat {F} 2>&1", f"cat {F} 2>/dev/null",
                    f"cat {F} &>/dev/null", f"cat {F} >/dev/null 2>&1", f"cat {F} 1>&2", f"cat {F} >&2 2>&-",
                    f"cat {F}", "grep -r foo .ergon/tasks", "find .ergon/tasks -name '*.md'", f"sort {F}",
                    f"diff {F} .ergon/tasks/items/T-2-y.md", "grep -rl foo .ergon/tasks | xargs grep -c bar",
                    "find .ergon/tasks -name '*.md' -exec grep -l x {} +", "find .ergon/tasks -name '*.md' 2>/dev/null | head",
                    "ls .ergon/tasks", "ls -la .ergon/tasks/", "ls -ln .ergon/tasks/items", "du -sh .ergon/tasks", "cd .ergon/tasks && ls",
                    "git log --oneline -- .ergon/tasks | head", "git log --grep apply -- .ergon/tasks/items", "git stash apply",
                    f"git diff --patch {F}", f"grep -rn 'patch' {F}", f"perl -ne 'print if /x/' {F}",
                    f"ruby -ne 'puts $_' {F}", f"awk '{{print $1}}' {F}", f"sort -n -k2 {F}",
                    f"curl -XPOST http://x -d @{F}", "echo '3 tasks' > /tmp/x", "sed -i 's/a/b/' ergon/tasks.py",
                    "cp tests/test_tasks.py /tmp/"]:
            with self.subTest(cmd=cmd):
                self.assertEqual(self.reason(cmd), "")

    def test_the_hook_refuses_them(self):
        """The same rule through `ergon hook guard`, as Claude Code runs it."""
        for cmd in [f"cat new.md 1> {self.F}", "grep -rl 'status: proposed' .ergon/tasks | xargs sed -i 's/a/b/'",
                    "grep -rl 'status: proposed' . | xargs sed -i 's/a/b/'"]:
            with self.subTest(cmd=cmd):
                self.assertIn(self.MSG, self.guard("Bash", {"command": cmd}) or "")
        self.assertIsNone(self.guard("Bash", {"command": f"cat {self.F} 2>&1 | head"}))


class TestWorkerFileToolsStayInWorktree(Project):
    """T-634: a dispatched worker's Edit/Write/MultiEdit/NotebookEdit change only its worktree
    (companion worktrees inside it) and the temp dirs; Monitor is judged as Bash; MCP tools are
    refused. The temp dirs are pinned to one folder here, since the test's own tree lives in temp."""

    def setUp(self):
        super().setUp()
        from unittest import mock
        from ergon import config as _config
        from ergon import gates as _gates
        _config.configure(self.root)
        self.g = _gates
        base = Path(self.tmp.name).resolve()
        self.wt, self.tmpd = base / "wt", base / "tmpd"
        (self.wt / "companion").mkdir(parents=True)
        self.tmpd.mkdir()
        p = mock.patch.object(_gates, "worker_temp_dirs", return_value=[str(self.tmpd)])
        p.start()
        self.addCleanup(p.stop)
        e = mock.patch.dict("os.environ", {_gates.WORKTREE_ENV: str(self.wt)})
        e.start()
        self.addCleanup(e.stop)

    def reason(self, tool, path, **kw):
        key = "notebook_path" if tool == "NotebookEdit" else "file_path"
        return self.g.guard_reason(tool, {key: str(path), "content": "x", "old_string": "a", "new_string": "b"},
                                   worker=True, cwd=str(self.wt), **kw)

    def test_outside_paths_are_refused(self):
        link = self.wt / "rc"
        link.symlink_to(Path.home() / ".zshrc")
        for path in [Path.home() / ".zshrc", self.root / ".git" / "hooks" / "pre-commit",
                     Path.home() / ".claude" / "settings.json", link]:
            for tool in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
                with self.subTest(path=path, tool=tool):
                    why = self.reason(tool, path) or ""
                    self.assertIn("outside your worktree", why)
                    self.assertIn("report", why)
        self.assertIn(str(Path.home() / ".zshrc"), self.reason("Write", link))

    def test_worktree_companion_and_temp_are_allowed(self):
        for path in [self.wt / "src" / "new.py", self.wt / "companion" / "a.py", self.tmpd / "scratch.txt"]:
            with self.subTest(path=path):
                self.assertIsNone(self.reason("Write", path))

    def test_without_worker_flag_the_rule_is_off(self):
        self.assertIsNone(self.g.guard_reason("Write", {"file_path": str(self.tmpd.parent / "x"), "content": ""},
                                              cwd=str(self.wt)))

    def event(self, tool, inp, read_only=False):
        ev = self.g.GuardEvent(tool, inp, str(self.wt), None)
        return self.g.guard_event("claude", ev, worker=True, read_only=read_only)

    def test_mcp_call_is_refused_and_matched(self):
        self.assertIn("can't map", self.event("mcp__github__push_files", {"repo": "x"}) or "")
        self.assertTrue(re.fullmatch(self.g.WORKER_GUARD_TOOLS, "mcp__github__push_files"))
        self.assertTrue(re.fullmatch(self.g.WORKER_GUARD_TOOLS, "Monitor"))

    def test_task_stop_is_allowed_for_a_worker_but_not_read_only(self):
        inp = {"task_id": "bkt5eql97"}
        self.assertIsNone(self.event("TaskStop", inp))
        self.assertIn("isn't a read-only tool", self.event("TaskStop", inp, read_only=True))

    def test_monitor_command_is_judged_as_bash(self):
        cmd = "ergon approve T-1"
        bash = self.g.guard_reason("Bash", {"command": cmd}, worker=True, cwd=str(self.wt))
        self.assertTrue(bash)
        self.assertEqual(self.event("Monitor", {"command": cmd, "description": "d"}), bash)
        self.assertIsNone(self.event("Monitor", {"command": "tail -f log.txt", "description": "d"}))
        self.assertIn("isn't a read-only tool", self.event("Monitor", {"command": "tail -f x"}, read_only=True))


class TestErgonWorktreeGuard(Project):
    def test_guard_protects_tracked_ergon_files_and_allows_worktree_edits(self):
        folder = self.root / ".ergon"
        folder.mkdir(exist_ok=True)
        rules = folder / "WORKER.md"
        rules.write_text("Use the task brief.\n")
        sh("git", "add", ".ergon/WORKER.md", cwd=self.root)
        sh("git", "commit", "-qm", "Add worker rules", cwd=self.root)
        def edit(path):
            return {"file_path": str(path), "old_string": "Use the task brief.", "new_string": "Follow the brief."}
        self.assertIn("tracked in the trunk's checkout", self.guard("Edit", edit(rules)) or "")
        self.assertIn("tracked in the trunk's checkout",
                      self.guard("Bash", {"command": "echo x >> .ergon/WORKER.md"}) or "")
        wt = folder / "worktrees" / "T-001"
        sh("git", "worktree", "add", "-q", "-b", "task/T-001", str(wt), cwd=self.root)
        self.assertIsNone(self.guard("Edit", edit(wt / ".ergon" / "WORKER.md"), "--worker", cwd=wt))


class TestGuardApprovalsFolder(Project):
    """T-923: only a Read reaches <state>/approvals through the file tools."""

    def test_edit_and_write_are_refused_and_read_passes(self):
        folder = self.root / ".ergon" / "tasks" / "approvals"
        folder.mkdir(parents=True)
        (folder / "1.txt").write_text("x\n")
        copy = self.root / "wt" / ".ergon" / "tasks" / "approvals" / "1.txt"
        for extra in ((), ("--worker",)):
            for path in (folder / "1.txt", folder / "new.txt.sig", copy):
                for tool, inp in (("Edit", {"old_string": "x", "new_string": "y"}), ("Write", {"content": "y"})):
                    with self.subTest(tool=tool, path=path, extra=extra):
                        why = self.guard(tool, {"file_path": str(path), **inp}, *extra)
                        self.assertIn("signed approvals", why or "")
                with self.subTest(tool="Read", path=path, extra=extra):
                    self.assertIsNone(self.guard("Read", {"file_path": str(path)}, *extra))


class TestBadConfigSyntax(Project):
    """T-772: a TOML error in .ergon/config.toml is one `ergon: .ergon/config.toml: ...` line, and the guard does
    not read it as "not an ergon project", which lets every call through."""

    BAD = "[standing]\nbudget = 20%\n"

    def break_config(self):
        cfg = self.root / ".ergon/config.toml"
        cfg.write_text(cfg.read_text() + "\n" + self.BAD)

    def test_a_syntax_error_is_one_line_naming_the_file_line_and_column(self):
        self.break_config()
        for args in (("set", "T-001", "status=done"), ("dispatch", "--status")):
            with self.subTest(args=args):
                r = self.ergon(*args, check=False)
                self.assertEqual(r.returncode, 1, r.stderr)
                self.assertNotIn("Traceback", r.stderr)
                lines = r.stderr.strip().splitlines()
                self.assertEqual(len(lines), 1, r.stderr)
                self.assertRegex(lines[0], r"^ergon: \.ergon/config\.toml: .* \(at line \d+, column \d+\)$")

    def test_a_syntax_error_is_bad_config_without_tomllib_too(self):
        # T-788: on Pythons before 3.11 the mini_toml path must raise BadConfig, not a plain NotConfigured.
        from unittest import mock
        from ergon import config as _config
        self.break_config()
        with mock.patch.dict(sys.modules, {"tomllib": None}):
            with self.assertRaises(_config.BadConfig) as ctx:
                _config.read_config(self.root / ".ergon/config.toml")
        self.assertRegex(str(ctx.exception), r"^\.ergon/config\.toml:\d+: ")

    def test_the_guard_still_refuses_with_a_syntax_error_in_the_config(self):
        rules = self.root / ".ergon" / "WORKER.md"
        rules.parent.mkdir(exist_ok=True)
        rules.write_text("Use the task brief.\n")
        sh("git", "add", ".ergon/WORKER.md", cwd=self.root)
        sh("git", "commit", "-qm", "Add worker rules", cwd=self.root)
        self.break_config()
        edit = {"file_path": str(rules), "old_string": "Use the task brief.", "new_string": "Follow the brief."}
        # every guard refuses, the interactive one too; none reads the error as "not an ergon project"
        for extra in ((), ("--worker",), ("--read-only",)):
            with self.subTest(extra=extra):
                why = self.guard("Edit", edit, *extra)
                self.assertIn("refuses", why or "")
                self.assertIn(".ergon/config.toml", why)


# ---------- T-843: approve runs a human task's Commands block, verifies the work and closes it ----------

FAKE_VERIFIER = fake_claude(r'''#!/usr/bin/env python3
import json, os
with open(os.environ["VERIFY_LOG"], "a") as f:
    f.write(os.getcwd() + "\n")
print(json.dumps({"type": "result", "result": os.environ.get("VERIFY_REPLY", "VERIFY: pass"),
                  "total_cost_usd": 0.01, "session_id": "s"}))
''').replace("#!/usr/bin/env python3", FAKE_SHEBANG)

# The second command fails while stop.txt exists, so a test makes it fail and a retry pass.
HUMAN_BLOCK = "```sh\n# Record the steps.\necho one >> ran.txt\ntest ! -f stop.txt\necho three >> ran.txt\n```\n"
HUMAN_BODY = "\n## What\n\nRecord the steps in ran.txt.\n\n## Done when\n\n- ran.txt lists the steps.\n\n## Commands\n\n{}"
ERGON_SH = f"{shlex.quote(sys.executable)} {shlex.quote(str(ERGON))}"

# Runs ergon with stamp_approved left as if each task still waits for its second approver: it stamps nothing.
SECOND_APPROVER = textwrap.dedent('''
    import sys
    sys.path.insert(0, sys.argv[1])
    sys.argv = ["ergon"] + sys.argv[2:]
    from ergon import cli, gates
    gates.stamp_approved = lambda todo, me=None, ratify=(): [t["id"] for t in todo]
    cli.main()
''')


class HumanProject(Project):
    """A human task T-001 with a Commands block, and a fake `claude` as the verifier: it logs its working
    directory to $VERIFY_LOG and replies $VERIFY_REPLY (default `VERIFY: pass`)."""

    def setUp(self):
        super().setUp()
        bindir = Path(self.tmp.name) / "bin"
        bindir.mkdir()
        (bindir / "claude").write_text(FAKE_VERIFIER)
        (bindir / "claude").chmod(0o755)
        self.verify_log = Path(self.tmp.name) / "verify.log"
        self.env = clean_env(PATH=f"{bindir}:{os.environ['PATH']}", ERGON_ASK_STDIN="1",
                             VERIFY_LOG=str(self.verify_log))
        self.human("Record the steps")

    def human(self, title, block=HUMAN_BLOCK, *extra):
        self.ergon("new", "task", title, "--tier", "human", *extra)
        tid = max(p.name[:5] for p in (self.root / ".ergon/tasks").rglob("T-*.md"))
        f = self.task_file(tid)
        head, sep, _ = f.read_text().partition("\n---\n")
        f.write_text(head + sep + HUMAN_BODY.format(block))
        return tid

    def approve(self, tid="T-001", inp="y\n", env=None):
        return self.ergon("approve", tid, inp=inp, env=env, check=False)

    def ran(self):
        f = self.root / "ran.txt"
        return f.read_text() if f.exists() else ""

    def verified(self):
        return self.verify_log.read_text().splitlines() if self.verify_log.exists() else []

    def rows(self, tid="T-001"):
        return [r for r in history(self.root) if r["task"] == tid and r["event"] != "window_call"]


class TestHumanCommands(HumanProject):
    def test_block_commands_splits_whole_lines_and_keeps_a_construct_whole(self):
        from ergon import gates
        self.assertEqual(gates.block_commands("```sh\n# c\necho a \\\n  b\n\nls\n```\n"), ["echo a \\\n  b", "ls"])
        for script in ("if true; then\n  echo a\nfi", "cat <<EOF\nx\nEOF", "echo 'a\nb'"):
            with self.subTest(script=script):
                self.assertEqual(gates.block_commands(f"```sh\n{script}\n```\n"), [script])

    def test_one_y_runs_the_block_in_order_from_the_main_checkout_verifies_and_closes(self):
        from ergon import tasks as T
        digest = T.brief_digest(T.parse(self.task_file("T-001")))  # the close's line changes it
        r = self.ergon("approve", "T-001", inp="y\n", cwd=self.root / ".ergon/tasks", check=False)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((self.root / "ran.txt").read_text(), "one\nthree\n")  # in the main checkout, not in tasks/
        self.assertLess(r.stdout.index("+ echo one >> ran.txt"), r.stdout.index("+ test ! -f stop.txt"))
        self.assertEqual([Path(p).resolve() for p in self.verified()], [self.root])
        self.assertEqual(self.status("T-001"), "done")
        events = [r["event"] for r in self.rows()]
        self.assertEqual([e for e in events if e in ("approved", "commands", "review", "closed")],
                         ["approved", "commands", "review", "closed"])
        row = next(r for r in self.rows() if r["event"] == "commands")
        self.assertEqual((row["count"], row["digest"]), (3, digest))
        self.assertIn("task-verify agent passed", self.task_file("T-001").read_text())

    def test_the_prompt_shows_the_whole_block_first_and_n_runs_and_approves_nothing(self):
        r = self.approve(inp="n\n")
        self.assertNotEqual(r.returncode, 0)
        before, prompt = r.stdout.split("[y/N]")[0].rsplit("\n", 1)
        self.assertIn(HUMAN_BLOCK, before + "\n")
        self.assertIn("verify the work", prompt)
        self.assertIn("close it on a pass", prompt)
        self.assertEqual((self.ran(), self.verified(), self.status("T-001")), ("", [], "proposed"))
        self.assertNotIn("approved", [r["event"] for r in self.rows()])

    def test_a_failed_command_stops_the_block_and_a_retry_runs_the_whole_block(self):
        (self.root / "stop.txt").write_text("")
        r = self.approve()
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual((self.ran(), self.verified(), self.status("T-001")), ("one\n", [], "ready"))
        text = self.task_file("T-001").read_text()
        self.assertIn("commands failed: command 2 of 3, `test ! -f stop.txt`, exited 1", text)
        self.assertNotIn("commands", [r["event"] for r in self.rows()])
        (self.root / "stop.txt").unlink()
        r = self.approve()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("(approved: the approval stands)", r.stdout)
        self.assertIn("run its commands", r.stdout)
        self.assertEqual((self.ran(), len(self.verified()), self.status("T-001")), ("one\none\nthree\n", 1, "done"))
        self.assertEqual([r["event"] for r in self.rows()].count("approved"), 1)  # the approval is reused

    def test_a_failed_verification_keeps_it_ready_and_a_retry_verifies_without_running_again(self):
        self.env["VERIFY_REPLY"] = "Looked.\nVERIFY: fail — ran.txt lacks step two"
        r = self.approve()
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual((self.ran(), len(self.verified()), self.status("T-001")), ("one\nthree\n", 1, "ready"))
        self.assertIn("verification failed: ran.txt lacks step two", self.task_file("T-001").read_text())
        self.assertNotIn("closed", [r["event"] for r in self.rows()])
        self.env["VERIFY_REPLY"] = "VERIFY: pass"
        r = self.approve()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("skip its commands", r.stdout)
        self.assertEqual((self.ran(), len(self.verified()), self.status("T-001")), ("one\nthree\n", 2, "done"))
        self.assertEqual([r["event"] for r in self.rows()].count("commands"), 1)

    def test_a_malformed_verifier_reply_doesnt_close(self):
        self.env["VERIFY_REPLY"] = "All good, I think: VERIFY: pass\nThanks"
        r = self.approve()
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.status("T-001"), "ready")
        self.assertIn("verification failed: the verifier didn't end with", self.task_file("T-001").read_text())

    def test_a_section_with_no_shell_block_is_approved_and_runs_nothing(self):
        tid = self.human("By hand", "Rotate the key in the web console.\n\n```text\necho no >> ran.txt\n```\n")
        r = self.approve(tid)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("Approve these 1 task(s)", r.stdout)
        self.assertEqual((self.ran(), self.verified(), self.status(tid)), ("", [], "ready"))

    def test_an_open_dependency_waits_and_a_retry_runs_once_it_is_done(self):
        self.ergon("new", "task", "First", "--tier", "haiku")  # T-002
        self.ergon("set", "T-001", "depends=T-002")
        r = self.approve()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("T-001 waits for T-002, so nothing ran", r.stdout)
        self.assertEqual((self.ran(), self.verified(), self.status("T-001")), ("", [], "ready"))
        r = self.approve()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("waits for T-002", r.stderr)
        self.assertNotIn("[y/N]", r.stdout)
        self.approve("T-002")
        self.ergon("close", "T-002", "--as", "done", "--reason", "done elsewhere", inp="y\n")
        r = self.approve()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((self.ran(), self.status("T-001")), ("one\nthree\n", "done"))

    def test_a_missing_second_approver_runs_nothing(self):
        r = sh(sys.executable, "-c", SECOND_APPROVER, str(ERGON.parent), "approve", "T-001", cwd=self.root,
               env=self.env, inp="y\n")
        self.assertIn("T-001 waits for another approver, so nothing ran", r.stdout)
        self.assertIn("`ergon approve T-001` runs its commands", r.stdout)
        self.assertEqual((self.ran(), self.verified(), self.status("T-001")), ("", [], "proposed"))

    def test_an_epic_id_and_review_i_approve_and_name_the_direct_approval(self):
        self.ergon("new", "epic", "Big thing")
        approve_epic(self)
        self.ergon("set", "T-001", "epic=E-001")
        tid = self.human("Second", HUMAN_BLOCK, "--epic", "E-001")
        r = self.approve("E-001")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for t in ("T-001", tid):
            self.assertIn(f"{t} has a Commands block: `ergon approve {t}` runs it", r.stdout)
            self.assertEqual(self.status(t), "ready")
        third = self.human("Third")
        r = self.ergon("review", "-i", inp="a\n", check=False)
        self.assertIn(f"{third} has a Commands block: `ergon approve {third}` runs it", r.stdout, r.stderr)
        self.assertEqual(self.status(third), "ready")
        self.assertEqual((self.ran(), self.verified()), ("", []))

    def test_a_brief_changed_at_the_prompt_runs_nothing(self):
        f = self.task_file("T-001")
        edit = [(f, "Record the steps in ran.txt.", "Record other steps.")]
        r = meanwhile(self, edit, "approve", "T-001", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual((self.ran(), self.verified(), self.status("T-001")), ("", [], "proposed"))
        f.write_text(f.read_text().replace("Record other steps.", "Record the steps in ran.txt."))
        (self.root / "stop.txt").write_text("")
        self.assertNotEqual(self.approve().returncode, 0)  # approved, ready, the block failed
        (self.root / "stop.txt").unlink()
        r = meanwhile(self, edit, "approve", "T-001", check=False)  # the retry's prompt
        self.assertIn("nothing ran", r.stderr)
        self.assertEqual((self.ran(), self.verified(), self.status("T-001")), ("one\n", [], "ready"))

    def test_an_ergon_command_in_the_block_takes_the_state_lock(self):
        self.human("Other", "```sh\nexit 0\n```\n")  # T-002
        block = f"```bash\n{ERGON_SH} set T-002 cod=5\necho one >> ran.txt\n```\n"
        f = self.task_file("T-001")
        f.write_text(f.read_text().replace(HUMAN_BLOCK, block))
        r = self.approve()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("\ncod: 5\n", self.task_file("T-002").read_text())
        self.assertEqual((self.ran(), self.status("T-001")), ("one\n", "done"))

    def test_a_block_that_approves_and_closes_its_own_task_runs_once_and_isnt_verified(self):
        block = (f"```sh\necho ran >> ran.txt\n{ERGON_SH} approve T-001\n"
                 f"echo y | {ERGON_SH} close T-001 --as done --reason 'closed by its block'\n```\n")
        f = self.task_file("T-001")
        f.write_text(f.read_text().replace(HUMAN_BLOCK, block))
        r = self.approve()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("a Commands block is running, so nothing runs here", r.stdout)
        self.assertIn("closed as done by its Commands block", r.stdout)
        self.assertEqual((self.ran(), self.verified(), self.status("T-001")), ("ran\n", [], "done"))
        self.assertEqual([r["event"] for r in self.rows()].count("closed"), 1)

    def test_a_blocked_task_that_waits_on_it_goes_ready(self):
        self.ergon("new", "task", "After", "--tier", "haiku")  # T-002
        self.ergon("set", "T-002", "depends=T-001")
        self.approve("T-002")
        self.ergon("set", "T-002", "status=blocked")
        with (self.root / ".ergon/tasks" / "runs" / "history.jsonl").open("a") as f:  # as dispatch blocks it
            f.write(json.dumps({"event": "blocked", "task": "T-002", "id": "abcdefabcdef",
                                "reason": "needs dependency", "at": "2026-01-01T00:00:00Z"}) + "\n")
        r = self.approve()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((self.status("T-001"), self.status("T-002")), ("done", "ready"))

    def test_an_agent_shell_is_refused_and_nothing_runs(self):
        agent = dict(self.env, CLAUDECODE="1")
        for status in ("proposed", "ready"):
            with self.subTest(status=status):
                r = self.approve(env=agent)
                self.assertIn("agent shell", r.stderr)
                self.assertEqual((self.ran(), self.verified(), self.status("T-001")), ("", [], status))
                stamp(self.task_file("T-001"))

    def test_the_epic_check_finishes_the_epic_on_the_close(self):
        self.ergon("new", "epic", "Big thing")
        approve_epic(self)
        self.ergon("set", "T-001", "epic=E-001")
        r = self.approve()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        epic = next((self.root / ".ergon/tasks/epics").glob("E-001-*"))
        self.assertIn("status: done", (epic / "EPIC.md").read_text())

    def test_a_second_approve_refuses_while_the_first_runs(self):
        stamp(self.task_file("T-001"))
        folder = self.root / ".ergon/tasks" / "runs" / "commands"
        folder.mkdir(parents=True, exist_ok=True)
        with open(folder / "T-001", "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            r = self.approve()
        self.assertIn("another `ergon approve T-001` runs or verifies its commands now", r.stderr)
        self.assertEqual((self.ran(), self.verified(), self.status("T-001")), ("", [], "ready"))


class TestHumanCommandsSigned(HumanProject):
    """[signing] in local mode: the approval and the close made by one `y` both verify, and a retry
    reuses the approval's signature."""
    config = '''
        trunk = "main"

        [signing]
        approvers = ".ergon/approvers"
    '''

    def setUp(self):
        super().setUp()
        keys = Path(self.tmp.name) / "keys"
        keys.mkdir()
        sh("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "a@example.com", "-f", str(keys / "a"), cwd=keys)
        (self.root / ".ergon" / "approvers").write_text(
            f'a@example.com namespaces="ergon" {(keys / "a.pub").read_text().strip()}\n')
        sh("git", "add", "-A", cwd=self.root)
        sh("git", "commit", "-qm", "approvers", cwd=self.root)
        sh("git", "config", "user.signingkey", str(keys / "a.pub"), cwd=self.root)

    def signed(self):
        texts = [p.read_text() for p in (self.root / ".ergon/tasks" / "approvals").glob("*.txt")]
        approvals = [t for t in texts if re.match(r"T-\d+ sha256(v2)?:", t)]
        return approvals, [t for t in texts if t not in approvals]

    def test_the_approval_and_the_close_both_verify_and_a_retry_reuses_the_approval(self):
        self.env["VERIFY_REPLY"] = "VERIFY: fail — not yet"
        self.assertNotEqual(self.approve().returncode, 0)
        self.env["VERIFY_REPLY"] = "VERIFY: pass"
        r = self.approve()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.status("T-001"), "done")
        approvals, decisions = self.signed()
        self.assertEqual(len(approvals), 1)  # the retry reused it
        self.assertEqual([d.splitlines()[1].split()[:2] for d in decisions], [["close", "T-001"]])
        self.assertNotIn("T-001:", self.ergon("check", check=False).stdout)
