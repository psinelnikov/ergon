"""Tests for `ergon diagnose` (split from test_ergon.py, T-436); shared fixtures live in test_ergon.py.

Run: python3 tests/run_parallel.py (in parallel), or python3 -m unittest discover -s tests
"""
import json
import os
import re
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_ergon import DIAGNOSE_FIX, DIAGNOSE_OPTIONS, DispatchProject, end, history, sh, stamp  # noqa: E402
from test_shared import throwaway_keys  # noqa: E402

# A fix that is other work than DIAGNOSE_FIX: another title, file and text (found.arbitrate, T-613).
OTHER_FIX = (DIAGNOSE_FIX.replace("TASK: Run the db tests against sqlite in memory", "TASK: Offer a fake db server")
             .replace("touches: tests/test_db.py", "touches: tests/conftest.py")
             .replace("Point the fixture at tests/test_db.py:12 to sqlite in memory.",
                      "Start a stub server in conftest that answers the driver's handshake.")
             .replace("- the db tests pass with no database server", "- conftest serves a stub on a free port"))
# DIAGNOSE_FIX in other words, on the same file: a likely duplicate, held (T-595/T-597's shape).
REWORDED_FIX = (DIAGNOSE_FIX.replace("TASK: Run the db tests against sqlite in memory",
                                     "TASK: Use an in-memory sqlite for the db tests")
                .replace("Point the fixture at tests/test_db.py:12 to sqlite in memory.",
                         "Switch the tests/test_db.py fixture to an in-memory sqlite database.")
                .replace("- the db tests pass with no database server", "- the db tests pass without a database server"))


class TestDiagnose(DispatchProject):
    """T-335: `ergon diagnose T-ID` runs a read-only agent in a blocked task's kept worktree and
    writes what it says to the task's Notes and a `diagnosed` history row. T-336: then it takes the
    NEXT step: files a fix, moves the task back to ready for a retry, or files a human task."""

    def setUp(self):
        super().setUp()
        self.seen = Path(self.tmp.name) / "diagnose.jsonl"
        self.env["FAKE_DIAGNOSE_SEEN"] = str(self.seen)
        self.env["FAKE_DIAGNOSE"] = ("Looked.\nDIAGNOSIS: the test database was down during the run\n"
                                     "NEXT: retry — the database is back up")

    def block(self, *titles):
        """File, approve and dispatch one task per title; each worker commits, leaves T-NNN.txt
        changed but uncommitted, and ends RESULT: blocked. Its quit round (T-828) does the same again."""
        for n, title in enumerate(titles or ("Make the thing",), 1):
            self.ergon("new", "task", title, "--tier", "haiku")
            stamp(self.task_file(f"T-{n:03d}"))
        env = dict(self.env, FAKE_RESULT="RESULT: blocked — the test db is down", FAKE_DIRTY="1")
        self.ergon("dispatch", env=env)
        for n in range(1, len(titles or "x") + 1):
            self.assertEqual(self.status(f"T-{n:03d}"), "blocked")

    def calls(self):
        return [json.loads(l) for l in self.seen.read_text().splitlines()] if self.seen.exists() else []

    def rows(self, event, tid="T-001"):
        return [r for r in history(self.root) if r["event"] == event and r["task"] == tid]

    def status_of(self, tree):
        return sh("git", "status", "--porcelain", "--untracked-files=all", cwd=tree).stdout

    def front(self, tid, text=None):
        """Task tid's frontmatter lines but status: and depends:, the ones a next step may change."""
        text = self.task_file(tid).read_text() if text is None else text
        head = text.split("\n---", 2)[0] if text.startswith("---") else text
        return [l for l in head.splitlines() if not l.startswith(("status:", "depends:"))]

    def depends(self, tid):
        m = re.search(r"^depends: \[(.*)\]$", self.task_file(tid).read_text(), re.M)
        return [x.strip() for x in m.group(1).split(",") if x.strip()] if m else []

    def test_capped_codex_diagnose_does_not_launch_a_cli(self):
        self.block()
        cfg = self.root / ".ergon/config.toml"
        cfg.write_text(cfg.read_text() + '\n[tiers.hard]\ncli = "codex"\nmodel = "test-model"\n')
        # A codex of the wrong version is refused, so the test never reaches the host's Codex account.
        fake = Path(self.env["PATH"].split(os.pathsep)[0]) / "codex"
        fake.write_text("#!/bin/sh\necho codex-cli 0.0.0\n")
        fake.chmod(0o755)
        result = self.ergon("diagnose", "T-001", "--budget", "1%", check=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn("refused", result.stdout)
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.rows("diagnosed"), [])

    def test_writes_the_diagnosis_once_per_block(self):
        self.block()
        wt = self.root / ".ergon" / "worktrees" / "T-001"
        before = self.task_file("T-001").read_text()
        out = self.ergon("diagnose", "T-001", "--budget", "1%").stdout
        self.assertIn("diagnosis: the test database was down during the run", out)
        self.assertIn("next: retry — the database is back up", out)
        blocked = self.rows("blocked")[-1]
        rows = self.rows("diagnosed")
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual((row["block"], row["next"], row["note"], row["cost"], row["where"], row["warning"]),
                         (blocked["at"], "retry", "the database is back up", 0.05, "worktree", None))
        self.assertEqual(row["diagnosis"], "the test database was down during the run")
        self.assertRegex(blocked["id"], r"^[0-9a-f]{12}$")
        self.assertEqual(row["block_id"], blocked["id"])
        self.assertTrue((self.root / row["log"]).exists())
        text = self.task_file("T-001").read_text()
        self.assertIn(f"diagnose: diagnosis: the test database was down during the run; next: retry — the "
                      f"database is back up (block of {blocked['at']}, 5h <1%, 7d <1%, log {row['log']})", text)  # its call, measured (T-821)
        # the retry (T-336): approved by a human, the brief as it was launched, no retry before; the
        # status is all it changed, and the human task the block filed (T-002) is still open
        waits = ("retry — moved to ready; it waits on T-002, the human task its block filed, and runs only once a "
                 "human closes T-002 or drops it with `ergon reject T-002 --reason R` (`ergon review` lists it)")
        self.assertIn(f"diagnosis next: {waits}", out)
        self.assertEqual(self.status("T-001"), "ready")
        self.assertIn(f"diagnose: diagnosis next: {waits}; a second block for the same reason, or a second retry, "
                      "waits for a human", text)
        self.assertEqual(self.front("T-001", before), self.front("T-001"))
        self.assertTrue(text.replace("status: ready", "status: blocked", 1).startswith(before.rstrip("\n")), text)
        self.assertEqual(sorted(p.name[:5] for p in (self.root / ".ergon/tasks").rglob("T-*.md")), ["T-001", "T-002"])
        [step] = self.rows("diagnosis_next")
        self.assertEqual((step["step"], step["moved"], step["block"], step["reason_key"], step["human"]),
                         ("retry", True, blocked["at"], "the test db is down", "T-002"))
        [moved] = self.rows("status")
        self.assertEqual((moved["from"], moved["to"], moved["by"]), ("blocked", "ready", "diagnose"))
        # it ran once, read-only, in the kept worktree, and its prompt carried the block
        [call] = self.calls()
        self.assertEqual(os.path.realpath(call["cwd"]), os.path.realpath(wt))
        argv, prompt = call["argv"], call["prompt"]
        self.assertEqual(argv[argv.index("--agent") + 1], "task-diagnose")
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "dontAsk")
        self.assertNotIn("--max-budget-usd", argv)
        allowed = argv[argv.index("--allowedTools") + 1].split(",")
        self.assertIn("Bash(git diff:*)", allowed)
        self.assertFalse([a for a in allowed if a in ("Edit", "Write", "Bash")], allowed)
        self.assertIn("Write", argv[argv.index("--disallowedTools") + 1].split(","))
        agent = json.loads(argv[argv.index("--agents") + 1])["task-diagnose"]
        self.assertEqual((agent["model"], agent["tools"]), ("claude-opus-5-5", ["Read", "Grep", "Glob", "Bash"]))
        hooks = json.loads(argv[argv.index("--settings") + 1])["hooks"]["PreToolUse"]
        self.assertEqual(hooks[0]["matcher"], "*")
        self.assertIn("hook guard --worker --read-only", hooks[0]["hooks"][0]["command"])
        self.assertIn("the test db is down", prompt)  # the reason
        self.assertIn('"event": "blocked"', prompt)  # the blocked row
        self.assertIn("title: Make the thing", prompt)  # the brief
        self.assertIn("did it", prompt)  # the run log's tail
        self.assertIn("Do the thing (T-001)", prompt)  # git log of the branch against its base
        # its diff: the quit round committed the first run's work, its uncommitted line and its own work
        self.assertIn("+++ b/T-001.txt\n@@ -0,0 +1,3 @@\n+work\n+more\n+work", prompt)
        self.assertIn(" M T-001.txt", prompt)  # what the worker left uncommitted
        self.assertIn("Never touch prod.", prompt)  # the worker rules
        fence = re.search(r"^<<<reason (\w+)>>>$", prompt, re.M).group(1)
        self.assertIn(f"<<<end {fence}>>>", prompt)
        # a ready task isn't diagnosed; the same block again is refused, and asks nothing
        r = self.ergon("diagnose", "T-001", check=False)
        self.assertIn("refused: T-001 is ready, not blocked", r.stderr)
        f = self.task_file("T-001")
        f.write_text(f.read_text().replace("status: ready", "status: blocked", 1))
        r = self.ergon("diagnose", "T-001", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(f"refused: T-001's block of {blocked['at']} was already diagnosed", r.stderr)
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(len(self.rows("diagnosed")), 1)

    def test_a_block_in_the_same_second_as_the_last_one_is_still_diagnosed(self):
        # T-363: a block is named by its row's id, not its second-resolution `at`
        self.block()
        self.ergon("diagnose", "T-001")
        first = self.rows("blocked")[-1]
        f = self.task_file("T-001")
        f.write_text(f.read_text().replace("status: ready", "status: blocked", 1))
        path = self.root / ".ergon/tasks" / "runs" / "history.jsonl"
        with path.open("a") as h:  # blocked again, recorded in the same second as the first block
            h.write(json.dumps(dict(first, id="0123456789ab")) + "\n")
        self.ergon("diagnose", "T-001")
        rows = self.rows("diagnosed")
        self.assertEqual([(r["block"], r["block_id"]) for r in rows],
                         [(first["at"], first["id"]), (first["at"], "0123456789ab")])
        # a blocked row from before T-363, with no id, is still named by its `at`: once only
        f.write_text(f.read_text().replace("status: ready", "status: blocked", 1))
        legacy = {k: v for k, v in first.items() if k != "id"}
        legacy["at"] = "2026-01-01T00:00:00+00:00"
        with path.open("a") as h:
            h.write(json.dumps(legacy) + "\n")
        self.ergon("diagnose", "T-001")
        last = self.rows("diagnosed")[-1]
        self.assertEqual(last["block"], legacy["at"])
        self.assertNotIn("block_id", last)
        f.write_text(f.read_text().replace("status: ready", "status: blocked", 1))
        r = self.ergon("diagnose", "T-001", check=False)
        self.assertIn(f"refused: T-001's block of {legacy['at']} was already diagnosed", r.stderr)

    def test_refuses_a_task_that_isnt_blocked_or_is_limited_or_asking(self):
        self.ergon("new", "task", "Not yet", "--tier", "haiku")
        r = self.ergon("diagnose", "T-001", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("refused: T-001 is proposed, not blocked: only a blocked task is diagnosed", r.stderr)
        f = self.task_file("T-001")
        plain = f.read_text().replace("status: proposed", "status: blocked")
        f.write_text(plain.replace("status: blocked", "status: blocked\nlimited: 2026-11-28T10:00:00Z worker"))
        r = self.ergon("diagnose", "T-001", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("refused: T-001 is parked by the usage limit (`limited: 2026-11-28T10:00:00Z worker`)", r.stderr)
        f.write_text(plain.replace("status: blocked", "status: blocked\nasking: s-1"))
        r = self.ergon("diagnose", "T-001", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("refused: T-001 waits on an answer to its worker's question", r.stderr)
        f.write_text(plain)  # blocked, but never by dispatch
        r = self.ergon("diagnose", "T-001", check=False)
        self.assertIn("refused: T-001 has no `blocked` history row to diagnose", r.stderr)
        r = self.ergon("diagnose", "T-404", check=False)
        self.assertIn("refused: no such task: T-404", r.stderr)
        self.assertEqual(self.calls(), [])

    def test_no_next_line_or_a_refused_block_writes_next_none_with_a_warning(self):
        self.block("One", "Two", "Three")
        self.env["FAKE_DIAGNOSE"] = "DIAGNOSIS: the fixture needs a server"
        out = self.ergon("diagnose", "T-001").stdout
        self.assertIn("warning: the reply has no NEXT line; written as next: none", out)
        [row] = self.rows("diagnosed")
        self.assertEqual((row["next"], row["warning"], row["task_block"]), ("none", "the reply has no NEXT line", None))
        self.assertIn("diagnosis: the fixture needs a server; next: none (the reply has no NEXT line)",
                      self.task_file("T-001").read_text())
        self.env["FAKE_DIAGNOSE"] = DIAGNOSE_FIX.replace("## Done when\n- the db tests pass with no database server\n", "")
        out = self.ergon("diagnose", "T-002").stdout
        self.assertIn("warning: NEXT: fix's TASK block (Run the db tests against sqlite in memory) is refused: "
                      "empty or missing `## Done when`; written as next: none", out)
        self.assertEqual(self.rows("diagnosed", "T-002")[0]["next"], "none")
        self.env["FAKE_DIAGNOSE"] = DIAGNOSE_FIX
        out = self.ergon("diagnose", "T-003").stdout
        self.assertIn("next: fix — Run the db tests against sqlite in memory (medium, bugfix; touches: "
                      "tests/test_db.py)", out)
        [row] = self.rows("diagnosed", "T-003")
        self.assertEqual(row["next"], "fix")
        self.assertEqual((row["task_block"]["title"], row["task_block"]["tier"], row["task_block"]["touches"],
                          row["task_block"]["done_when"]),
                         ("Run the db tests against sqlite in memory", "medium", ["tests/test_db.py"],
                          "- the db tests pass with no database server"))
        self.assertIn("next: fix — Run the db tests against sqlite in memory (medium, bugfix)",
                      self.task_file("T-003").read_text())
        # Three tasks, their three human tasks, and T-003's fix; next: none
        # filed nothing for T-001 or T-002
        self.assertEqual(len(list((self.root / ".ergon/tasks").rglob("T-*.md"))), 7)
        self.assertEqual([r["task"] for r in history(self.root) if r["event"] == "diagnosis_next"], ["T-003"])
        self.assertEqual((self.status("T-001"), self.status("T-002")), ("blocked", "blocked"))

    def test_an_agent_that_writes_in_the_worktree_writes_nothing(self):
        self.block()
        self.env["FAKE_DIAGNOSE_WRITE"] = "T-001.txt"  # relative: in the worktree it runs in
        r = self.ergon("diagnose", "T-001", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("a checkout or the task's worktree changed during the diagnosis", r.stdout)
        self.assertNotIn("diagnosis:", self.task_file("T-001").read_text())
        self.assertEqual(self.rows("diagnosed"), [])
        [failed] = self.rows("diagnose_failed")
        self.assertEqual(failed["cost"], 0.05)
        del self.env["FAKE_DIAGNOSE_WRITE"]  # a run that wrote nothing doesn't use up the block
        self.ergon("diagnose", "T-001")
        self.assertEqual(len(self.rows("diagnosed")), 1)

    def test_the_guard_runs_read_only_and_git_status_is_unchanged(self):
        self.block()
        wt = self.root / ".ergon" / "worktrees" / "T-001"
        main_before, wt_before = self.status_of(self.root), self.status_of(wt)
        heads = [sh("git", "rev-parse", "HEAD", cwd=x).stdout for x in (self.root, wt)]
        self.assertIn(" M T-001.txt", wt_before)  # the worker's uncommitted change is there to be read
        decisions = Path(self.tmp.name) / "decisions.jsonl"
        calls = [{"tool_name": "Bash", "tool_input": {"command": "echo oops >> T-001.txt"}},
                 {"tool_name": "Bash", "tool_input": {"command": "git commit -qam sneaky"}},
                 {"tool_name": "Bash", "tool_input": {"command": "git checkout -- T-001.txt"}},
                 {"tool_name": "Write", "tool_input": {"file_path": str(wt / "T-001.txt"), "content": "x\n"}},
                 {"tool_name": "Bash", "tool_input": {"command": "git diff && git log --oneline -1"}},
                 {"tool_name": "Read", "tool_input": {"file_path": str(wt / "T-001.txt")}}]
        self.env.update(FAKE_DIAGNOSE_TOOLS=json.dumps(calls), FAKE_DIAGNOSE_DECISIONS=str(decisions))
        self.ergon("diagnose", "T-001")
        seen = [json.loads(l) for l in decisions.read_text().splitlines()]
        self.assertEqual([bool(s["denied"]) for s in seen], [True] * 4 + [False] * 2, seen)
        for s in seen[:4]:
            self.assertIn("is read-only", s["denied"][0])
        self.assertEqual(self.status_of(wt), wt_before)
        self.assertEqual(self.status_of(self.root), main_before)
        self.assertEqual([sh("git", "rev-parse", "HEAD", cwd=x).stdout for x in (self.root, wt)], heads)
        self.assertEqual(len(self.rows("diagnosed")), 1)

    def test_with_the_worktree_gone_it_reads_the_branch_from_the_main_checkout(self):
        self.block()
        sh("git", "worktree", "remove", "--force", str(self.root / ".ergon" / "worktrees" / "T-001"), cwd=self.root)
        out = self.ergon("diagnose", "T-001").stdout
        self.assertIn("in the main checkout", out)
        [call] = self.calls()
        self.assertEqual(os.path.realpath(call["cwd"]), os.path.realpath(self.root))
        self.assertIn("the task's worktree is gone, so read task/T-001 through `git show", call["prompt"])
        self.assertIn("Do the thing (T-001)", call["prompt"])  # the branch is still read through git
        self.assertEqual(self.rows("diagnosed")[0]["where"], "main checkout")

    # ---------- the next step (T-336) ----------

    def test_a_fix_is_filed_ready_by_inheritance_or_proposed(self):
        self.block("One", "Two", "Three", "Four")  # T-001..T-004 blocked; T-005 the human task their
        # identical blocks share (T-613)
        fronts = {t: self.front(t) for t in ("T-001", "T-002", "T-003", "T-004")}
        # a bugfix with touches, from a human-approved task in local mode: ready by inheritance
        self.env["FAKE_DIAGNOSE"] = DIAGNOSE_FIX
        out = self.ergon("diagnose", "T-001").stdout
        self.assertIn("diagnosis next: fix — filed T-009 (ready, approved by inheritance); T-001 now depends on it",
                      out)
        text = self.task_file("T-009").read_text()
        self.assertEqual(self.status("T-009"), "ready", text)
        self.assertIn("\napproved: auto bugfix follow-up of T-001 (root T-001, Tester 2026-01-01)\n", text)
        self.assertIn("\nsource: T-001\n", text)
        self.assertIn("\ntouches: [tests/test_db.py]\n", text)
        self.assertIn("## Done when\n- the db tests pass with no database server\n", text)
        self.assertEqual(self.depends("T-001"), ["T-005", "T-009"])
        self.assertEqual(self.status("T-001"), "blocked")
        [apr] = self.rows("approved", "T-009")
        self.assertEqual((apr["by"], apr["parent"], apr["root"], apr["depth"]), ("auto", "T-001", "T-001", 1))
        [step] = self.rows("diagnosis_next")
        self.assertEqual((step["step"], step["filed"], step["status"]), ("fix", "T-009", "ready"))
        self.assertIn("diagnose: diagnosis next: fix — filed T-009 (ready, approved by inheritance)",
                      self.task_file("T-001").read_text())
        # a feature is proposed for a human, with its options (other work than T-009: T-613 would hold a lookalike)
        self.env["FAKE_DIAGNOSE"] = OTHER_FIX.replace("category: bugfix", "category: feature").replace(
            "END TASK", DIAGNOSE_OPTIONS + "END TASK")
        out = self.ergon("diagnose", "T-002").stdout
        self.assertIn("diagnosis next: fix — filed T-010 (proposed: category feature is a feature: a human "
                      "approves it); T-002 now depends on it", out)
        text = self.task_file("T-010").read_text()
        self.assertEqual(self.status("T-010"), "proposed", text)
        self.assertRegex(text, r"(?m)^approved:\s*$")
        self.assertIn("## Options\nCrux: whether the tests need a real server\n- minimal: sqlite in memory\n", text)
        self.assertEqual(self.rows("approved", "T-010"), [])
        self.assertEqual(self.depends("T-002"), ["T-006", "T-010"])
        # a bugfix that touches nothing is proposed too
        self.env["FAKE_DIAGNOSE"] = DIAGNOSE_FIX.replace("touches: tests/test_db.py", "touches:").replace(
            "TASK: Run the db tests against sqlite in memory", "TASK: Skip the db tests when no server answers")
        out = self.ergon("diagnose", "T-003").stdout
        self.assertIn("diagnosis next: fix — filed T-011 (proposed: no touches: declared); T-003 now depends on it",
                      out)
        self.assertEqual(self.status("T-011"), "proposed")
        self.assertEqual(self.rows("approved", "T-011"), [])
        # a fix that depends on the blocked task would never run: it isn't filed
        self.env["FAKE_DIAGNOSE"] = DIAGNOSE_FIX.replace("depends:\n", "depends: T-004\n")
        out = self.ergon("diagnose", "T-004").stdout
        self.assertIn("diagnosis next: fix not filed — its depends: (T-004) leads back to T-004, a cycle; it waits "
                      "for a human", out)
        self.assertFalse(list((self.root / ".ergon/tasks").rglob("T-012-*.md")))
        self.assertEqual(self.depends("T-004"), ["T-008"])
        # no step changed a blocked task's tier, touches: or any other field but status and depends
        self.assertEqual({t: self.front(t) for t in fronts}, fronts)

    def test_a_fix_already_filed_is_joined_held_or_suppressed(self):
        """T-613: a NEXT: fix is arbitrated against the tracker before it is filed."""
        self.block("One", "Two", "Three", "Four")  # T-005 the human task their identical blocks share
        self.env["FAKE_DIAGNOSE"] = DIAGNOSE_FIX
        self.ergon("diagnose", "T-001")
        self.assertEqual(self.status("T-009"), "ready")
        # the exact same fix for another blocked task: it waits on T-009, and nothing is filed
        out = self.ergon("diagnose", "T-002").stdout
        joined = "fix — joins T-009, the same work as T-009 (ready): filed nothing; T-002 now depends on it"
        self.assertIn(f"diagnosis next: {joined}", out)
        self.assertIn(f"diagnose: diagnosis next: {joined}", self.task_file("T-002").read_text())
        self.assertEqual(self.depends("T-002"), ["T-006", "T-009"])
        self.assertFalse(list((self.root / ".ergon/tasks").rglob("T-010-*.md")))
        [step] = self.rows("diagnosis_next", "T-002")
        self.assertEqual((step["joined"], step["filed"], step["status"]), ("T-009", "T-009", "ready"))
        # T-595/T-597: the same fix in other words, on the same file: filed proposed, held, never ready
        self.env["FAKE_DIAGNOSE"] = REWORDED_FIX
        out = self.ergon("diagnose", "T-003").stdout
        self.assertRegex(out, r"diagnosis next: fix — filed T-010 \(proposed: possible duplicate of T-009 \(T-009: "
                              r"shares tests/test_db.py and \d+% of its words\): held proposed for a human")
        text = self.task_file("T-010").read_text()
        self.assertEqual(self.status("T-010"), "proposed")
        self.assertRegex(text, r"(?m)^approved:\s*$")
        self.assertIn("diagnose: possible duplicate of T-009", text)
        self.assertEqual(self.rows("approved", "T-010"), [])
        self.assertEqual(self.rows("diagnosis_next", "T-003")[0]["held"], ["T-009"])
        self.assertEqual(self.rows("created", "T-010")[0]["held"], ["T-009"])
        self.assertEqual(self.depends("T-003"), ["T-007", "T-010"])
        from ergon import config, found
        config.configure(self.root)
        self.assertFalse(found.inherit_after_fill("T-010"))
        self.assertEqual(self.status("T-010"), "proposed")
        # a human drops T-009: the same fix again is suppressed, not filed a second time
        f = self.task_file("T-009")
        f.write_text(f.read_text().replace("status: ready", "status: dropped", 1))
        self.env["FAKE_DIAGNOSE"] = DIAGNOSE_FIX
        out = self.ergon("diagnose", "T-004").stdout
        self.assertIn("diagnosis next: fix not filed — the same work as T-009, which a human dropped; it waits for "
                      "a human", out)
        self.assertEqual(self.depends("T-004"), ["T-008"])
        self.assertFalse(list((self.root / ".ergon/tasks").rglob("T-011-*.md")))
        self.assertEqual(self.rows("diagnosis_next", "T-004")[0]["suppressed"], "T-009")

    def test_a_distinct_fix_sharing_a_file_still_inherits(self):
        self.block("One", "Two")  # T-003 the human task
        self.env["FAKE_DIAGNOSE"] = DIAGNOSE_FIX
        self.ergon("diagnose", "T-001")
        self.assertEqual(self.status("T-005"), "ready")
        self.env["FAKE_DIAGNOSE"] = (
            DIAGNOSE_FIX.replace("TASK: Run the db tests against sqlite in memory",
                                 "TASK: Name the slowest db test in the timing report")
            .replace("Point the fixture at tests/test_db.py:12 to sqlite in memory.",
                     "Print the slowest test's name after the timing table.")
            .replace("- the db tests pass with no database server", "- the timing report names the slowest test"))
        out = self.ergon("diagnose", "T-002").stdout
        self.assertIn("diagnosis next: fix — filed T-006 (ready, approved by inheritance); T-002 now depends on it", out)

    def retried_section(self):
        out = self.ergon("review").stdout
        m = re.search(r"\nRETRIED, WAITING ON ITS QUESTION \((\d+)\)(.*?)(?:\n\n[A-Z]|\Z)", out, re.S)
        return m and (int(m[1]), m[2])

    def test_a_retry_waits_on_its_question_until_a_human_rejects_it(self):
        """T-361, the operator option: the retry leaves the dependency on the human task its block
        filed; `ergon review` lists it, and rejecting that task releases the retry, which then runs."""
        self.block()
        self.ergon("diagnose", "T-001")
        self.assertEqual((self.status("T-001"), self.depends("T-001"), self.status("T-002")),
                         ("ready", ["T-002"], "proposed"))
        [created] = self.rows("created", "T-002")
        self.assertEqual((created["by"], created["source"]), ("blocked", "T-001"))
        # it waits: dispatch doesn't run it while the question is open
        self.ergon("dispatch", "--ids", "T-001")
        self.assertEqual(self.status("T-001"), "ready")
        n, got = self.retried_section()
        self.assertEqual(n, 1)
        self.assertIn("  T-001  easy    Make the thing", got)
        self.assertIn("waits on T-002", got)
        self.assertIn("question T-002: ", got)
        self.assertIn("act: ergon reject T-002 --reason R  (drops the question; T-001 runs at the next dispatch)", got)
        before = self.task_file("T-001").read_text()
        r = self.ergon("reject", "T-002", "--reason", "the db is back; no question left",
                       env=dict(self.env, ERGON_ASK_STDIN="1"), inp="y\n")
        self.assertIn("T-001 no longer waits on T-002: its diagnosis's retry runs at the next dispatch", r.stdout)
        self.assertEqual((self.status("T-002"), self.status("T-001"), self.depends("T-001")),
                         ("dropped", "ready", []))
        text = self.task_file("T-001").read_text()
        self.assertIn("review: T-002, the question its block filed, was rejected by Tester (the db is back; no "
                      "question left); the diagnosis's retry no longer waits on it", text)
        self.assertEqual(self.front("T-001", before), self.front("T-001"))  # depends: is all it changed
        [rej] = self.rows("rejected", "T-002")
        self.assertEqual(rej["released"], ["T-001"])
        self.assertIsNone(self.retried_section())
        self.ergon("dispatch", "--ids", "T-001")
        self.assertEqual(self.status("T-001"), "done")

    def test_only_a_retry_for_the_newest_block_is_listed_or_released(self):
        """A blocked task's question, or a retry for an earlier block, isn't released by a reject."""
        self.block()
        r = self.ergon("reject", "T-002", "--reason", "no", env=dict(self.env, ERGON_ASK_STDIN="1"), inp="y\n")
        self.assertNotIn("no longer waits", r.stdout)
        self.assertEqual(self.depends("T-001"), ["T-002"])  # still blocked: no retry to release
        self.assertNotIn("released", self.rows("rejected", "T-002")[0])
        # a task retried for an earlier block: a newer `blocked` row (dispatched again by hand) hides it
        f = self.task_file("T-001")
        f.write_text(f.read_text().replace("depends: [T-002]", "depends: []").replace("status: blocked", "status: ready", 1))
        env = dict(self.env, FAKE_RESULT="RESULT: blocked — the cache is cold")
        self.ergon("dispatch", "--ids", "T-001", env=env)  # files T-003
        self.ergon("diagnose", "T-001")
        self.assertEqual((self.status("T-001"), self.depends("T-001")), ("ready", ["T-003"]))
        self.assertEqual(self.retried_section()[0], 1)
        hist = self.root / ".ergon/tasks" / "runs" / "history.jsonl"
        hist.write_text(hist.read_text() + json.dumps(dict(at="2026-11-30T10:00:00+00:00", task="T-001", epic=None,
                                                           event="blocked", id="feedfeedfeed", reason="later")) + "\n")
        self.assertIsNone(self.retried_section())
        # review -i's reject takes the same path; with no retry for the newest block it releases nothing
        r = self.ergon("review", "-i", env=dict(self.env, ERGON_ASK_STDIN="1"), inp="r\nnot now\nq\n", check=False)
        self.assertEqual(self.status("T-003"), "dropped", r.stdout + r.stderr)
        self.assertEqual(self.depends("T-001"), ["T-003"])

    def test_review_i_reject_releases_a_retry(self):
        self.block()
        self.ergon("diagnose", "T-001")
        r = self.ergon("review", "-i", env=dict(self.env, ERGON_ASK_STDIN="1"), inp="r\nnot needed\nq\n", check=False)
        self.assertIn("T-001 no longer waits on T-002", r.stdout, r.stderr)
        self.assertEqual((self.status("T-002"), self.depends("T-001")), ("dropped", []))
        self.assertEqual(self.rows("rejected", "T-002")[0]["released"], ["T-001"])

    def test_a_retry_is_refused_once_it_blocked_again_for_the_same_reason(self):
        self.block()
        self.ergon("diagnose", "T-001")
        self.assertEqual(self.status("T-001"), "ready")
        f = self.task_file("T-001")  # the human task T-002 is out of the way (depends isn't in the brief)
        f.write_text(f.read_text().replace("depends: [T-002]", "depends: []"))
        env = dict(self.env, FAKE_RESULT="RESULT: blocked — the test db is down")
        self.ergon("dispatch", "--ids", "T-001", env=env)
        self.assertEqual(self.status("T-001"), "blocked")
        out = self.ergon("diagnose", "T-001").stdout
        first = self.rows("diagnosis_next")[0]
        self.assertIn(f"diagnosis next: none — it blocked again for the same reason (the test db is down) after the "
                      f"retry of {first['at']}, so NEXT: retry isn't acted on; it waits for a human", out)
        self.assertEqual(self.status("T-001"), "blocked")
        # the same question again: its open human task T-002 is reused, not filed twice (T-613)
        self.assertEqual(self.depends("T-001"), ["T-002"])
        self.assertIn("it waits for a human", f.read_text().split("diagnosis next: ")[-1])
        second = self.rows("diagnosis_next")[-1]
        self.assertEqual((second["step"], second["wanted"]), ("none", "retry"))
        self.assertNotIn("moved", second)
        self.assertEqual(len(self.rows("status")), 1)  # the first retry's, no second
        # once only, whatever NEXT says: a fix isn't filed either
        f.write_text(f.read_text().replace("status: blocked", "status: ready", 1).replace("depends: [T-002]",
                                                                                          "depends: []"))
        self.ergon("dispatch", "--ids", "T-001", env=env)
        self.env["FAKE_DIAGNOSE"] = DIAGNOSE_FIX
        out = self.ergon("diagnose", "T-001").stdout
        self.assertIn("so NEXT: fix isn't acted on; it waits for a human", out)
        self.assertEqual(self.depends("T-001"), ["T-002"])  # the block's human task, reused, and no fix
        self.assertEqual(len(list((self.root / ".ergon/tasks").rglob("T-*.md"))), 2)

    def test_a_second_retry_is_refused_for_a_reworded_reason_until_a_new_approval(self):
        # T-362: one retry per approval, whatever the reason, so a worker's rewording can't earn a second
        self.block()
        self.ergon("diagnose", "T-001")
        self.assertEqual(self.status("T-001"), "ready")
        first = self.rows("diagnosis_next")[0]
        f = self.task_file("T-001")
        f.write_text(f.read_text().replace("depends: [T-002]", "depends: []"))
        reworded = "RESULT: blocked — the database server could not be reached while the suite ran"
        self.ergon("dispatch", "--ids", "T-001", env=dict(self.env, FAKE_RESULT=reworded))
        self.assertEqual(self.status("T-001"), "blocked")
        out = self.ergon("diagnose", "T-001").stdout
        second = self.rows("diagnosis_next")[-1]
        self.assertNotEqual(second["reason_key"], first["reason_key"])  # the same-reason rule alone misses it
        self.assertIn(f"diagnosis next: retry refused — it was already retried once since its approval (the retry "
                      f"of {first['at']}), and a second retry needs a new approval; it waits for a human", out)
        self.assertEqual(self.status("T-001"), "blocked")
        self.assertEqual((second["step"], second.get("moved")), ("retry", None))
        self.assertIn("retried once since its approval", second["refused"])
        self.assertEqual(len(self.rows("status")), 1)  # the first retry's, no second
        # a human's new approval (an `approved` row, after the retry) earns one more retry
        digest = [r for r in self.rows("dispatched") if not r.get("after")][-1]["digest"]  # not a quit round's
        path = self.root / ".ergon/tasks" / "runs" / "history.jsonl"
        with path.open("a") as h:
            h.write(json.dumps(dict(at=second["at"], task="T-001", epic=None, event="approved", by="Tester",
                                    digest=digest)) + "\n")
        f.write_text(f.read_text().replace("status: blocked", "status: ready", 1).replace("depends: [T-003]",
                                                                                          "depends: []"))
        self.ergon("dispatch", "--ids", "T-001", env=dict(self.env, FAKE_RESULT=reworded + " again"))
        self.assertEqual(self.status("T-001"), "blocked")
        out = self.ergon("diagnose", "T-001").stdout
        self.assertIn("diagnosis next: retry — moved to ready", out)
        self.assertEqual(self.status("T-001"), "ready")

    def test_a_retry_is_refused_for_an_edited_brief(self):
        self.block()
        f = self.task_file("T-001")
        f.write_text(f.read_text().replace("## What\n", "## What\nAlso rewrite the parser.\n", 1))
        out = self.ergon("diagnose", "T-001").stdout
        self.assertRegex(out, r"diagnosis next: retry refused — its brief changed since it was approved "
                              r"\(approved sha256:\w{8}, now sha256:\w{8}\); it waits for a human")
        self.assertEqual(self.status("T-001"), "blocked")
        [step] = self.rows("diagnosis_next")
        self.assertEqual(step["step"], "retry")
        self.assertNotIn("moved", step)
        self.assertEqual(self.rows("status"), [])

    def test_a_retry_refusal_names_a_v2_digest(self):
        # A Constraints section is outside v1, so the brief is v2 when approved and when edited:
        # both digests in the message carry the sha256v2 label.
        self.ergon("new", "task", "Make the thing", "--tier", "haiku")
        f = self.task_file("T-001")
        f.write_text(f.read_text() + "\n## Constraints\nnone\n")
        stamp(f)
        self.ergon("dispatch", env=dict(self.env, FAKE_RESULT="RESULT: blocked — the test db is down",
                                        FAKE_DIRTY="1"))
        self.assertEqual(self.status("T-001"), "blocked")
        f.write_text(f.read_text().replace("## What\n", "## What\nAlso rewrite the parser.\n", 1))
        out = self.ergon("diagnose", "T-001").stdout
        self.assertRegex(out, r"diagnosis next: retry refused — its brief changed since it was approved "
                              r"\(approved sha256v2:\w{8}, now sha256v2:\w{8}\)")

    def test_a_retry_refusal_labels_a_v1_approval_edited_into_v2(self):
        # Approved as v1, then edited to add a Constraints section (outside v1): the approved side
        # keeps the label its history row recorded, the current side reads sha256v2.
        self.block()
        f = self.task_file("T-001")
        f.write_text(f.read_text() + "\n## Constraints\nnone\n")
        out = self.ergon("diagnose", "T-001").stdout
        self.assertRegex(out, r"diagnosis next: retry refused — its brief changed since it was approved "
                              r"\(approved sha256:\w{8}, now sha256v2:\w{8}\)")

    def test_a_retry_refusal_reads_a_row_without_a_label(self):
        # A row from before rows held the label: the approved side takes the current brief's label.
        self.block()
        path = self.root / ".ergon/tasks" / "runs" / "history.jsonl"
        rows = [json.loads(x) for x in path.read_text().splitlines()]
        for r in rows:
            r.pop("digest_label", None)
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))
        f = self.task_file("T-001")
        f.write_text(f.read_text().replace("## What\n", "## What\nAlso rewrite the parser.\n", 1))
        out = self.ergon("diagnose", "T-001").stdout
        self.assertRegex(out, r"\(approved sha256:\w{8}, now sha256:\w{8}\)")

    def test_a_retry_is_refused_when_an_auto_approval_no_longer_holds(self):
        self.ergon("new", "task", "Source", "--tier", "sonnet")
        stamp(self.task_file("T-001"))
        self.env.update(FAKE_FOUND="Fix X — y breaks\nTOUCHES: a.py\nDONE WHEN: ok\nCATEGORY: bugfix")
        self.ergon("dispatch", "--ids", "T-001")
        self.assertEqual((self.status("T-001"), self.status("T-002")), ("done", "ready"))
        del self.env["FAKE_FOUND"]
        self.ergon("dispatch", "--ids", "T-002", env=dict(self.env, FAKE_RESULT="RESULT: blocked — the test db is down"))
        self.assertEqual(self.status("T-002"), "blocked")
        f = self.task_file("T-001")  # its root's approval goes, so the inherited one goes with it
        f.write_text(re.sub(r"(?m)^approved:.*$", "approved:", f.read_text()))
        out = self.ergon("diagnose", "T-002").stdout
        self.assertIn("diagnosis next: retry refused — its approval doesn't hold: its parent T-001 isn't approved "
                      "(not approved); it waits for a human", out)
        self.assertEqual(self.status("T-002"), "blocked")

    def test_a_red_gate_is_rerun_on_a_clean_base_before_a_retry(self):
        for cmd, want in (("test ! -f T-001.txt", "ready"), ("echo still-red; exit 3", "blocked")):
            with self.subTest(cmd):
                self.setUp()
                toml = self.root / ".ergon/config.toml"
                toml.write_text(f"verify_rounds = 0\nverify = {json.dumps(cmd)}\n" + toml.read_text())
                self.ergon("new", "task", "Gated", "--tier", "sonnet")
                stamp(self.task_file("T-001"))
                self.ergon("dispatch")
                self.assertEqual(self.status("T-001"), "blocked")
                [blocked] = self.rows("blocked")
                self.assertEqual(blocked["gate"], "runtime")
                out = self.ergon("diagnose", "T-001").stdout
                self.assertEqual(self.status("T-001"), want, out)
                [step] = self.rows("diagnosis_next")
                self.assertEqual((step["reason_key"], step["gate"]),
                                 ("verify (runtime gate)", {"layer": "runtime", "green": want == "ready"}))
                if want == "ready":
                    self.assertIn("diagnosis next: retry — moved to ready (the runtime gate is green on a clean "
                                  "base); a second block", out)
                else:
                    self.assertIn("diagnosis next: retry refused — the runtime gate is still red on a clean main: "
                                  "still-red; it waits for a human", out)

    def test_a_failing_worktree_add_in_the_gate_rerun_is_tried_again(self):
        """T-637: a parallel prune can make the first add die. A fake git fails the gate rerun's
        first `fails` adds: one is retried past; one that keeps failing refuses with git's whole
        `fatal:` line."""
        fatal = ("fatal: could not open '/a/long/path/" + "x" * 200 + "/.git/worktrees/T-001-harden/locked' "
                 "for writing: No such file or directory")
        for fails, want in ((1, "ready"), (99, "blocked")):
            with self.subTest(fails=fails):
                self.setUp()
                toml = self.root / ".ergon/config.toml"
                toml.write_text('verify_rounds = 0\nverify = "test ! -f T-001.txt"\n' + toml.read_text())
                self.ergon("new", "task", "Gated", "--tier", "sonnet")
                stamp(self.task_file("T-001"))
                self.ergon("dispatch")
                self.assertEqual(self.status("T-001"), "blocked")
                count = Path(self.tmp.name) / "adds"
                shim = Path(self.tmp.name) / "bin" / "git"
                shim.write_text(f"""#!/bin/sh
case "$*" in *"worktree add --detach"*T-001-harden*)
    echo x >> "{count}"
    if [ "$(wc -l < "{count}")" -le {fails} ]; then
        echo "Preparing worktree (detached HEAD 007a3e9)" >&2
        echo "{fatal}" >&2
        exit 128
    fi ;;
esac
exec "{shutil.which("git")}" "$@"
""")
                shim.chmod(0o755)
                out = self.ergon("diagnose", "T-001").stdout
                self.assertEqual(self.status("T-001"), want, out)
                tries = len(count.read_text().splitlines())
                if want == "ready":
                    self.assertEqual(tries, 2)
                else:
                    self.assertGreater(tries, 1)
                    self.assertIn("retry refused — couldn't rerun the runtime gate on a clean main: "
                                  f"{fatal}; it waits for a human", out)

    def test_a_long_replan_files_a_whole_title_and_an_uncut_what(self):
        self.block()
        note = ("Pick the db the tests run against. " + "Option A keeps the shared one and adds a retry, "
                "option B gives each run its own and drops the retry loop entirely; " * 8).strip()
        self.assertGreater(len(note), 400)
        self.env["FAKE_DIAGNOSE"] = f"DIAGNOSIS: db\nNEXT: replan — {note}"
        self.ergon("diagnose", "T-001")
        text = self.task_file("T-003").read_text()
        self.assertIn("\ntitle: Settle what blocks T-001\n", text)
        self.assertIn(f"## What\n{note}\n", text)

    def test_a_sandbox_only_block_is_a_retry_and_files_no_human_task(self):
        """T-761: the agent file tells diagnose that the gates run outside the worker's sandbox."""
        agent = (Path(__file__).resolve().parent.parent / "agents" / "task-diagnose.md").read_text()
        self.assertRegex(agent, r"(?s)caused only by the worker's sandbox.*gates run outside that sandbox.*NEXT: retry")
        self.block()
        self.env["FAKE_DIAGNOSE"] = ("DIAGNOSIS: tests opening /dev/tty failed in the worker's sandbox\n"
                                     "NEXT: retry — the gates run outside the sandbox")
        self.ergon("diagnose", "T-001")
        self.assertEqual(list((self.root / ".ergon/tasks").rglob("T-003-*.md")), [])
        self.assertEqual([r["next"] for r in self.rows("diagnosed")], ["retry"])

    def test_a_replan_files_a_human_task_the_blocked_task_depends_on(self):
        self.block()
        before = self.front("T-001")
        self.env["FAKE_DIAGNOSE"] = ("DIAGNOSIS: the task needs the companion repo it doesn't touch\n"
                                     "NEXT: replan — decide the scope\n"
                                     "TASK: Decide the scope\ntier: human\ntier_why: A human decides\n"
                                     "category: chore\ntouches:\ndepends:\n## What\n"
                                     "add acme/public to touches: and size it hard\n## Done when\nScope is set.\n"
                                     "## Commands\n```sh\n# Show the task.\nergon show T-001\n```\nEND TASK\n")
        out = self.ergon("diagnose", "T-001").stdout
        self.assertIn("diagnosis next: replan — filed T-003 (human, proposed); T-001 now depends on it", out)
        text = self.task_file("T-003").read_text()
        self.assertIn("\ntier: human\n", text)
        self.assertIn("\ntier_why: A human decides\n", text)
        self.assertIn("\ncategory: chore\n", text)
        self.assertIn("## Done when\nScope is set.", text)
        self.assertIn("## Commands\n```sh", text)
        self.assertIn("\nsource: T-001\n", text)
        self.assertIn("## What\nadd acme/public to touches: and size it hard\n", text)
        self.assertEqual(self.status("T-003"), "proposed")
        self.assertEqual(self.depends("T-001"), ["T-002", "T-003"])
        self.assertEqual(self.status("T-001"), "blocked")
        self.assertEqual(self.front("T-001"), before)  # the replan asks for touches and tier; it changes neither
        [created] = self.rows("created", "T-003")
        self.assertEqual(created["by"], "diagnose")
        # T-338: `ergon review` shows the diagnosis and the filed re-plan from the real rows
        out = self.ergon("review").stdout
        blocked = out.split("\nBLOCKED (1)", 1)[1]
        self.assertIn("diagnosis: the task needs the companion repo it doesn't touch", blocked)
        self.assertIn("next: re-plan T-003 (proposed)", blocked)
        self.assertIn("act: ergon approve T-003", blocked)

    def test_a_close_is_suggested_and_files_nothing(self):
        """T-733: NEXT: close writes the suggestion to the Notes line and the row, and changes nothing else."""
        self.block()  # diagnose = false here, so the block filed the human task T-002
        before = self.front("T-001")
        evidence = "T-640 did it in 1a2b3c4 on main; " + "the retry loop is gone there too, " * 14 + "see ergon/x.py"
        self.assertGreater(len(evidence), 400)  # kept whole: it becomes the close's reason
        self.env["FAKE_DIAGNOSE"] = f"DIAGNOSIS: the work already landed\nNEXT: close — done — {evidence}"
        out = self.ergon("diagnose", "T-001").stdout
        human = "T-002, the human task its block filed, is still proposed: `ergon reject T-002 --reason R` drops it"
        step = f"close — suggested as done: {evidence}; {human}; a human decides"
        self.assertIn(f"diagnosis next: {step}", out)
        self.assertIn(f"diagnose: diagnosis next: {step}", self.task_file("T-001").read_text())
        self.assertEqual((self.status("T-001"), self.depends("T-001"), self.front("T-001")),
                         ("blocked", ["T-002"], before))
        self.assertEqual(sorted(p.name[:5] for p in (self.root / ".ergon/tasks").rglob("T-*.md")), ["T-001", "T-002"])
        self.assertEqual(self.rows("status"), [])
        self.assertEqual(self.rows("diagnosed")[0]["next"], "close")
        [row] = self.rows("diagnosis_next")
        self.assertEqual((row["step"], row["as"], row["evidence"], row["human"], row["block_id"]),
                         ("close", "done", evidence, "T-002", self.rows("blocked")[0]["id"]))
        self.assertNotIn("filed", row)
        blocked = self.ergon("review").stdout.split("\nBLOCKED (1)", 1)[1]
        self.assertIn(f"next: close suggested as done: {evidence}; {human}\n", blocked)
        self.assertIn(f"act: ergon close T-001 --as done --reason '{evidence}'\n", blocked)
        # the agent is told about it, in its prompt and in its own file
        self.assertIn("`NEXT: close — dropped — <evidence>`", self.calls()[0]["prompt"])
        agent = (Path(__file__).resolve().parent.parent / "agents" / "task-diagnose.md").read_text()
        self.assertIn("`NEXT: close — done — <evidence>`", agent)
        # once the human task is dropped, the suggestion stops naming it
        self.ergon("reject", "T-002", "--reason", "moot", inp="y\n", env=dict(self.env, ERGON_ASK_STDIN="1"))
        self.assertNotIn("T-002", self.ergon("review").stdout.split("\nBLOCKED (1)", 1)[1])

    def test_a_close_without_its_word_or_evidence_is_next_none(self):
        self.block()
        hist = self.root / ".ergon/tasks" / "runs" / "history.jsonl"
        fresh, text = hist.read_text(), self.task_file("T-001").read_text()
        for reply, why in (("close — T-640 did it", "starts with neither `done —` nor `dropped —`"),
                           ("close", "starts with neither"),
                           ("close — done | dropped — T-640 did it", "starts with neither"),
                           ("close — done or dropped — T-640 did it", "starts with neither"),
                           ("close — done", "close — done gives no evidence"),
                           ("close — dropped — …", "close — dropped gives no evidence")):
            with self.subTest(reply=reply):
                hist.write_text(fresh)  # the block undiagnosed again
                self.task_file("T-001").write_text(text)
                self.env["FAKE_DIAGNOSE"] = f"DIAGNOSIS: moot\nNEXT: {reply}"
                out = self.ergon("diagnose", "T-001").stdout
                self.assertRegex(out, rf"warning: .*{re.escape(why)}.*written as next: none")
                [row] = self.rows("diagnosed")
                self.assertEqual(row["next"], "none")
                self.assertIn(why, row["warning"])
                self.assertEqual(self.rows("diagnosis_next"), [])
                self.assertIn("next: none (", self.task_file("T-001").read_text())
        for reply in ("close — dropped — T-640 did it", "close - dropped - T-640 did it",
                      "**close** — `dropped`: T-640 did it", "CLOSE: Dropped — T-640 did it"):
            with self.subTest(reply=reply):
                hist.write_text(fresh)
                self.task_file("T-001").write_text(text)
                self.env["FAKE_DIAGNOSE"] = f"DIAGNOSIS: moot\nNEXT: {reply}"
                self.ergon("diagnose", "T-001")
                [row] = self.rows("diagnosis_next")
                self.assertEqual((row["as"], row["evidence"]), ("dropped", "T-640 did it"))

    def test_a_close_is_suggested_after_a_retry_for_the_same_reason_too(self):
        """The once-only rule stops a step that could loop. A suggestion moves nothing, so it stays."""
        self.block()
        self.ergon("diagnose", "T-001")  # the retry
        f = self.task_file("T-001")
        f.write_text(f.read_text().replace("depends: [T-002]", "depends: []"))
        self.ergon("dispatch", "--ids", "T-001", env=dict(self.env, FAKE_RESULT="RESULT: blocked — the test db is down"))
        self.env["FAKE_DIAGNOSE"] = "DIAGNOSIS: moot\nNEXT: close — dropped — T-640 removed the db on main"
        self.ergon("diagnose", "T-001")
        row = self.rows("diagnosis_next")[-1]
        # T-002, the first block's question, was reused for this one, so the suggestion names it
        self.assertEqual((row["step"], row["as"], row["human"]), ("close", "dropped", "T-002"))
        self.assertEqual((self.status("T-001"), self.depends("T-001")), ("blocked", ["T-002"]))

    def test_a_replan_with_commands_files_them_whole_on_their_own_lines(self):
        self.block()
        self.env["FAKE_DIAGNOSE"] = ("DIAGNOSIS: the tier is wrong\nNEXT: replan — size it hard\n"
                                     "TASK: Decide tier\ntier: human\ntier_why: Human decision\n"
                                     "category: chore\ntouches:\ndepends:\n## What\nDecide tier.\n"
                                     "## Done when\nTier is set.\nEND TASK\n")
        self.ergon("diagnose", "T-001")
        text = self.task_file("T-003").read_text()
        self.assertIn("title: Settle what blocks T-001", text)
        self.assertNotIn("```", text)  # the fallback is a sentence, with no fenced block
        self.assertNotIn("status=ready", text)
        self.assertIn("empty or missing `## Commands`", self.task_file("T-001").read_text())

    def test_a_replan_without_commands_adds_no_command_list(self):
        self.block()
        self.env["FAKE_DIAGNOSE"] = "DIAGNOSIS: x\nNEXT: replan — size it hard"
        self.ergon("diagnose", "T-001")
        self.assertNotIn("Suggested commands", self.task_file("T-003").read_text())

    def test_replan_cycle_files_fallback(self):
        self.block()
        self.env["FAKE_DIAGNOSE"] = ("DIAGNOSIS: scope\nNEXT: replan — decide scope\n"
                                     "TASK: Decide scope\ntier: human\ntier_why: Human decides\n"
                                     "category: chore\ntouches:\ndepends: T-001\n## What\nDecide scope.\n"
                                     "## Done when\nScope is set.\n## Commands\nNo command applies.\nEND TASK\n")
        self.ergon("diagnose", "T-001")
        self.assertIn("title: Settle what blocks T-001", self.task_file("T-003").read_text())
        self.assertIn("cycle", self.task_file("T-001").read_text())

    def test_commands_guidance_requires_safe_repeatable_manual_free_blocks(self):
        from ergon import breakdown, diagnose
        for text in (diagnose.PROMPT, breakdown.BLOCK_FORMAT,
                     (Path(__file__).parent.parent / "agents/task-diagnose.md").read_text(),
                     (Path(__file__).parent.parent / "agents/task-breakdown.md").read_text()):
            flat = " ".join(text.split())
            self.assertIn("safe to repeat after a partial failure", flat)
            self.assertIn("no fenced block", flat)
            self.assertIn("approve and close commands", flat)
            self.assertNotIn("never run by ergon", flat)

    def test_diagnosis_refuses_commands_on_agent_block(self):
        from ergon.diagnose import parse_reply
        reply = DIAGNOSE_FIX.replace("END TASK", "## Commands\nNo command applies.\nEND TASK")
        result = parse_reply(reply, {})
        self.assertEqual(result["next"], "none")
        self.assertIn("only for human", result["warning"])


class TestStandaloneDiagnoseChooser(DispatchProject):
    """T-885: with two providers listed, `ergon diagnose` runs as an agent call on the chooser's
    one pick, and its "asking" line names the model that runs."""

    def check(self, readings, want):
        import argparse
        from ergon import diagnose
        from test_breakdown import run_on_pick
        TestDiagnose.block(self)
        args = argparse.Namespace(id="T-001", budget=None, timeout=1)
        reply = "DIAGNOSIS: the test database was down during the run\nNEXT: none"
        out, routes = run_on_pick(self, diagnose.diagnose, args, readings, reply)
        [(role, cli, model)] = routes
        self.assertEqual((role, cli), ("diagnose", want))
        self.assertIn(f"diagnose T-001: asking {model} (read-only", out)
        self.assertIn("diagnosis: the test database was down during the run", out)

    def test_diagnose_runs_on_codex_when_codex_has_more_room(self):
        from test_breakdown import CODEX_ROOM
        self.check(CODEX_ROOM, "codex")

    def test_diagnose_runs_on_claude_when_claude_has_more_room(self):
        from test_breakdown import CLAUDE_ROOM
        self.check(CLAUDE_ROOM, "claude")


class TestDependencyRelease(DispatchProject):
    def block(self, reason="the db is down"):
        self.ergon("dispatch", "--ids", "T-001", env=dict(self.env, FAKE_RESULT=f"RESULT: blocked — {reason}"))
        self.assertEqual(self.status("T-001"), "blocked")

    def setUp(self):
        super().setUp()
        self.ergon("new", "task", "Make the thing", "--tier", "haiku")
        stamp(self.task_file("T-001"))
        self.f = self.task_file("T-001")

    def scan(self):
        self.ergon("dispatch", "--ids", "T-002")

    def assert_held(self):
        before = self.f.read_text()
        rows = [r for r in history(self.root) if r["task"] == "T-001"]
        self.scan()
        self.assertEqual(self.status("T-001"), "blocked")
        self.assertEqual(self.f.read_text(), before)
        self.assertEqual([r for r in history(self.root) if r["task"] == "T-001"], rows)

    def test_edited_brief_can_be_approved_and_released(self):
        self.block()
        end(self.task_file("T-002"), "done")
        self.f.write_text(self.f.read_text().replace("## What\n", "## What\nChange the parser.\n", 1))
        out = self.ergon("review").stdout
        self.assertIn("ergon approve T-001", out)
        out = self.ergon("approve", "T-001", env=dict(self.env, ERGON_ASK_STDIN="1"), inp="y\n").stdout
        self.assertIn("its brief changed", out)
        self.assertEqual(self.status("T-001"), "ready")
        approved = [r for r in history(self.root) if r["task"] == "T-001" and r["event"] == "approved"]
        from ergon import tasks
        self.assertEqual(approved[-1]["digest"], tasks.brief_digest(tasks.parse(self.f)))

    def test_parks_close_suggestions_and_dropped_dependencies_hold_the_block(self):
        self.block()
        dep = self.task_file("T-002")
        end(dep, "dropped")
        self.assert_held()
        end(dep, "done")
        original = self.f.read_text()
        for mark in ("limited: 2099-01-01T00:00:00Z worker", "asking: yes"):
            with self.subTest(mark=mark):
                self.f.write_text(original.replace("status: blocked\n", f"status: blocked\n{mark}\n"))
                self.assert_held()
        self.f.write_text(original)
        self.ergon("diagnose", "T-001", env=dict(self.env, FAKE_DIAGNOSE=
                   "DIAGNOSIS: the work already landed\nNEXT: close — done — T-002 did it"))
        self.assert_held()

    def test_a_dependency_done_before_the_newest_block_does_not_release_it(self):
        self.block()
        end(self.task_file("T-002"), "done")
        self.scan()
        self.assertEqual(self.status("T-001"), "ready")
        self.block("another fault")
        # Ignore the new human task to isolate the old, already done dependency.
        self.ergon("set", "T-001", "depends=T-002")
        self.assert_held()

    def test_release_does_not_spend_or_reset_the_retry_cap(self):
        self.block()
        retry = dict(self.env, FAKE_DIAGNOSE="DIAGNOSIS: transient fault\nNEXT: retry — it has passed")
        self.ergon("diagnose", "T-001", env=retry)
        self.assertEqual(self.status("T-001"), "ready")
        end(self.task_file("T-002"), "done")
        self.block("the fixtures need editing")
        end(self.task_file("T-003"), "done")
        self.scan()
        self.assertEqual(self.status("T-001"), "ready")
        self.block("a third fault")
        out = self.ergon("diagnose", "T-001", env=retry).stdout
        self.assertIn("retried once since its approval", out)
        self.assertEqual(self.status("T-001"), "blocked")
        steps = [r for r in history(self.root) if r["task"] == "T-001" and r["event"] == "diagnosis_next"]
        self.assertEqual(len(steps), 2)
        self.assertTrue(steps[0]["moved"])
        self.assertNotIn("moved", steps[1])


class TestBaseRedVictims(DispatchProject):
    """T-614: tasks blocked on a gate that is red on a clean base too wait on the one gate-fix task,
    with no agent diagnosis, and are retried with no agent once it is done and the gate is green."""

    diagnose = True  # dispatch's standing diagnosis is on: the base-red step takes its place
    calls, rows = TestDiagnose.calls, TestDiagnose.rows

    def setUp(self):
        super().setUp()
        self.seen = Path(self.tmp.name) / "diagnose.jsonl"
        self.env["FAKE_DIAGNOSE_SEEN"] = str(self.seen)
        self.env["FAKE_DIAGNOSE"] = "Looked.\nDIAGNOSIS: the trunk is red\nNEXT: replan — fix the trunk"
        home = Path(self.tmp.name) / "home"  # a fix round resumes the worker's session (FAKE_FIX_RESULT)
        home.mkdir()
        self.env.update(HOME=str(home), FAKE_TRANSCRIPT_AGE="0")
        self.env.pop("CLAUDE_CONFIG_DIR", None)

    def victims(self):
        toml = self.root / ".ergon/config.toml"
        toml.write_text('verify = "test -f fixed.txt"\n' + toml.read_text())
        for n in (1, 2):
            self.ergon("new", "task", f"Victim {n}", "--tier", "haiku")
            stamp(self.task_file(f"T-00{n}"))
        self.env["FAKE_FIX_RESULT"] = "looked\nRESULT: blocked \u2014 outside: trunk is broken"
        out = self.ergon("dispatch").stdout
        [fix] = [p for p in (self.root / ".ergon/tasks").rglob("T-*.md") if "gate green on" in p.read_text()]
        fid = fix.name[:5]
        for tid in ("T-001", "T-002"):
            self.assertEqual(self.status(tid), "blocked", out)
            self.assertIn(fid, self.task_file(tid).read_text())
            [d] = self.rows("diagnosed", tid)
            self.assertEqual((d["next"], d["cost"], d["fix"]), ("wait", 0, fid), out)
            self.assertIn(f"it waits on {fid}", self.task_file(tid).read_text())
        self.assertEqual(self.calls(), [], out)  # no agent diagnosis
        self.assertFalse([p for p in (self.root / ".ergon/tasks").rglob("T-*.md")
                          if "tier: human" in p.read_text() or "by: diagnose" in p.read_text()])
        r = self.ergon("diagnose", "T-001", check=False)
        self.assertIn(f"it waits on {fid}", r.stderr)
        self.assertEqual(self.calls(), [])
        out = self.ergon("dispatch").stdout  # a second scan writes nothing again
        self.assertEqual(len(self.rows("diagnosed")), 1, out)
        self.assertEqual(self.rows("diagnosis_next"), [], out)
        return fid

    def close(self, fid, st):
        """Close the gate fix as its own worker or a human would (status only: what the step reads)."""
        f = self.task_file(fid)
        f.write_text(f.read_text().replace("status: proposed", f"status: {st}", 1))

    def test_victims_wait_then_retry_once_the_fix_is_done_and_the_gate_green(self):
        fid = self.victims()
        (self.root / "fixed.txt").write_text("ok\n")
        sh("git", "add", "-A", cwd=self.root)
        sh("git", "commit", "-qm", "gate fixed", cwd=self.root)
        self.close(fid, "done")
        out = self.ergon("dispatch").stdout
        for tid in ("T-001", "T-002"):
            [step] = self.rows("diagnosis_next", tid)
            self.assertEqual((step["step"], step.get("moved"), step["gate"]),
                             ("retry", True, {"layer": "runtime", "green": True}), out)
        self.assertEqual(self.calls(), [], out)

    def test_a_fix_done_with_the_gate_still_red_or_dropped_retries_nothing(self):
        for st in ("done", "dropped"):
            with self.subTest(st):
                self.setUp()
                fid = self.victims()
                self.close(fid, st)
                out = self.ergon("dispatch").stdout
                for tid in ("T-001", "T-002"):
                    self.assertEqual(self.status(tid), "blocked", out)
                    [step] = self.rows("diagnosis_next", tid)
                    self.assertFalse(step.get("moved"), out)
                    self.assertIn("still red" if st == "done" else f"{fid}, the gate fix", step["refused"])
                    self.assertIn("waits for a human", self.task_file(tid).read_text())
                self.assertEqual(self.calls(), [], out)
                self.assertFalse([p for p in (self.root / ".ergon/tasks").rglob("T-*.md") if "tier: human" in p.read_text()])
                out = self.ergon("dispatch").stdout  # visible once, not looping
                self.assertEqual(len(self.rows("diagnosis_next")), 1, out)


class TestDiagnoseDelegatedFix(DispatchProject):
    """T-493: in a signed mode ([signing] in local mode), a fix that `ergon diagnose` files and approves
    by delegation writes the `approved` history row with auto_approval's extra fields (`delegated`,
    `parent_digest`), as found.py does. Invariant: the blocked task's brief delegates the fix's category
    under `follow_ups:` and its signed approval verifies, so auto_approval returns those fields."""
    config = DispatchProject.config + '''
        [signing]
        approvers = ".ergon/approvers"
    '''

    def setUp(self):
        super().setUp()
        self.env["FAKE_DIAGNOSE"] = DIAGNOSE_FIX
        self.env["ERGON_ASK_STDIN"] = "1"
        self.keys = Path(self.tmp.name) / "keys"
        shutil.copytree(throwaway_keys(), self.keys)
        (self.root / ".ergon" / "approvers").write_text(
            f'a@example.com namespaces="ergon" {(self.keys / "a.pub").read_text().strip()}\n')
        sh("git", "add", "-A", cwd=self.root)
        sh("git", "commit", "-qm", "approvers", cwd=self.root)
        sh("git", "config", "user.signingkey", str(self.keys / "a.pub"), cwd=self.root)

    def test_a_delegated_fix_records_delegated_and_parent_digest(self):
        from ergon import tasks as T
        self.ergon("new", "task", "One", "--tier", "haiku")
        f = self.task_file("T-001")
        f.write_text(f.read_text().replace("\ntier_why:", "\nfollow_ups: [bugfix]\ntier_why:", 1))
        self.ergon("approve", "T-001", inp="y\n")
        env = dict(self.env, FAKE_RESULT="RESULT: blocked — the test db is down", FAKE_DIRTY="1")
        self.ergon("dispatch", env=env)
        self.assertEqual(self.status("T-001"), "blocked")
        self.ergon("diagnose", "T-001")
        # T-002 is the human task the block filed; the fix is T-003
        self.assertEqual(self.status("T-003"), "ready", self.task_file("T-003").read_text())
        d = T.brief_digest(T.parse(self.task_file("T-001")))
        [apr] = [r for r in history(self.root) if r["event"] == "approved" and r["task"] == "T-003"]
        self.assertEqual((apr["by"], apr["category"], apr["delegated"], apr["parent_digest"]),
                         ("auto", "bugfix", "bugfix", d))

    def test_diagnose_fix_chain_inherits_through_correction_and_containment(self):
        from ergon import tasks as T
        self.ergon("new", "task", "One", "--tier", "haiku")
        f = self.task_file("T-001")
        f.write_text(f.read_text().replace("\ntier_why:", "\nfollow_ups: [bugfix]\ntier_why:", 1))
        self.ergon("approve", "T-001", inp="y\n")
        env = dict(self.env, FAKE_RESULT="RESULT: blocked — the test db is down", FAKE_DIRTY="1")
        self.ergon("dispatch", env=env)
        self.env["FAKE_INTENT"] = "correction"
        self.ergon("diagnose", "T-001")
        self.assertEqual(self.status("T-003"), "ready")
        self.ergon("dispatch", env=env)
        self.assertEqual(self.status("T-003"), "blocked")
        self.env["FAKE_INTENT"] = "containment"
        self.env["FAKE_DIAGNOSE"] = OTHER_FIX
        self.ergon("diagnose", "T-003")
        rows = [r for r in history(self.root) if r["event"] == "diagnosis_next" and r["task"] == "T-003"]
        child = rows[-1]["filed"]
        self.assertEqual(self.status(child), "ready")
        root, parent, fix = (T.parse(self.task_file(t)) for t in ("T-001", "T-003", child))
        self.assertEqual(T.intent_of(parent, root), "correction")
        self.assertEqual(T.intent_of(fix, parent), "containment")
        [apr] = [r for r in history(self.root) if r["event"] == "approved" and r["task"] == child]
        self.assertEqual((apr["by"], apr["parent"], apr["root"], apr["depth"]),
                         ("auto", "T-003", "T-001", 2))


class TestFollowUpsDefaultDiagnose(DispatchProject):
    """T-506: a fix block that is a feature, and the gate-red task found.file_gate_fix files, get
    follow_ups_default; a bugfix block doesn't (preset_follow_ups only presets features)."""
    config = '''
        follow_ups_default = ["chore", "bugfix"]
        ''' + DispatchProject.config
    LINE = "\nfollow_ups: [chore, bugfix]\n"

    def test_a_feature_fix_block_gets_it_and_a_bugfix_block_doesnt(self):
        for n in (1, 2):
            self.ergon("new", "task", f"Make {n}", "--tier", "haiku")
            stamp(self.task_file(f"T-{n:03d}"))
        self.ergon("dispatch", env=dict(self.env, FAKE_RESULT="RESULT: blocked — db down", FAKE_DIRTY="1"))
        feature = DIAGNOSE_FIX.replace("category: bugfix", "category: feature\nsingle: sqlite is the only variant")
        for tid, reply in (("T-001", feature), ("T-002", DIAGNOSE_FIX)):
            self.env["FAKE_DIAGNOSE"] = reply
            out = self.ergon("diagnose", tid).stdout
            self.assertIn("filed T-", out)
        fixes = {p.read_text() for p in (self.root / ".ergon/tasks").rglob("T-*.md")
                 if "source: T-00" in p.read_text() and "tier: medium" in p.read_text()}
        self.assertEqual(sorted("follow_ups:" in t for t in fixes), [False, True])
        [t] = [t for t in fixes if "follow_ups:" in t]
        self.assertIn(self.LINE, t)
        self.assertIn("category: feature", t)

    def test_a_gate_red_task_gets_it(self):
        home = Path(self.tmp.name) / "home"
        home.mkdir()
        self.env.update(HOME=str(home), FAKE_TRANSCRIPT_AGE="0")
        self.env.pop("CLAUDE_CONFIG_DIR", None)
        self.ergon("new", "task", "Make the thing", "--tier", "haiku")
        stamp(self.task_file("T-001"))
        cfg = self.root / ".ergon/config.toml"
        cfg.write_text(cfg.read_text().replace('worker_rules = ".ergon/WORKER.md"', 'worker_rules = ".ergon/WORKER.md"\n'
                       'verify = "echo broken trunk; exit 1"'))
        self.env["FAKE_FIX_RESULT"] = "looked\nRESULT: blocked \u2014 outside: trunk is broken"
        self.ergon("dispatch")
        [fix] = list((self.root / ".ergon/tasks" / "items").glob("T-002*"))
        self.assertIn("title: Make runtime gate green on", fix.read_text())
        self.assertIn(self.LINE, fix.read_text())
