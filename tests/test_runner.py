"""Headless command and result contracts."""
import contextlib
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ergon import budget as budget_rules
from ergon import (breakdown, codex, codex_worker, config, diagnose, fill, found, gitops, grade, harden, history,
                   runner, tasks, weakening, worker)
from test_ergon import REAL_LOOKUPS, fake_lookups, has_repro_sandbox  # noqa: E402


def lookup_cli(test, name, reply, code=None):
    """Put a fake `name` CLI first on PATH that prints `reply` (or runs `code`), and use the real
    lookup that runs it. The CLI appends each call's arguments to lookup-bin/calls."""
    bindir = test.cwd / "lookup-bin"
    bindir.mkdir(exist_ok=True)
    script = bindir / name
    script.write_text(f"#!{sys.executable}\nimport json, sys\n"
                      f"open({str(bindir / 'calls')!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n')\n"
                      + (code or f"sys.stdout.write({reply!r})\n"))
    script.chmod(0o755)
    test.enterContext(patch.dict(os.environ, {"PATH": f"{bindir}:{os.environ['PATH']}"}))
    test.enterContext(patch.object(runner, f"_{name}_models", REAL_LOOKUPS[name]))
    runner.LOOKUPS.clear()


def lookup_calls(test, name):
    calls = test.cwd / "lookup-bin" / "calls"
    return len(calls.read_text().splitlines()) if calls.exists() else 0


def claude_reply(*models):
    return json.dumps({"type": "control_response", "response": {
        "subtype": "success", "request_id": "initialize", "response": {"models": list(models)}}}) + "\n"


def codex_reply(*entries):
    """`codex debug models` output: each entry is (slug, visibility, levels)."""
    return json.dumps({"models": [{"slug": slug, "visibility": visibility,
                                   "supported_reasoning_levels": [{"effort": level} for level in levels]}
                                  for slug, visibility, levels in entries]})


CODEX_ACCEPTED = ("codex-cli 0.178.0", "codex-cli 0.178.1", "codex-cli 0.179.0", "codex-cli 1.0.0")
CODEX_REFUSED = ("codex-cli 0.177.4", "codex-cli 0.178.0-alpha.5", "codex-cli", "")

USAGE_SESSION = "01a293b3-e1c1-7ba2-a3c7-547024580662"
USAGE_FACTS = ("turn 20.8s", "tool calls 4", "files changed by recorded patches 1", "src.py",
               "commands failed 1", "exit 1", "tokens in 28,000, out 500, cache-read 10,000, thinking 100, total 28,500",
               "peak context window input 6.0%", "highest usage limit 17%", "last commands", "echo <command>",
               "final message", "Full <final> message\nRESULT: blocked", "reasoning summaries", "Checked the parser.")


def write_usage_rollout(runs, where, *, reasoning=True):
    """A fixture in the format of the saved T-810 rollout."""
    key = hashlib.sha256(os.fsencode(where.resolve())).hexdigest()
    path = runs / "codex-workers" / key / "sessions/2026/12/20" / f"rollout-test-{USAGE_SESSION}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    events = []

    def add(kind, payload, time="13:46:11"):
        events.append(dict(timestamp=f"2026-12-20T{time}Z", type=kind, payload=payload))

    add("session_meta", {"id": USAGE_SESSION}, "13:46:10")
    add("event_msg", {"type": "task_started", "turn_id": "first"}, "13:46:10")
    for i in range(4):
        add("response_item", {"type": "custom_tool_call", "name": "exec", "call_id": str(i)})
    for command, code in ((["cat", "AGENTS.md"], 0), (["sh", "-c", "echo <command>"], 1)):
        add("event_msg", {"type": "item_completed", "item": {"type": "CommandExecution", "command": command,
                                                              "status": "completed", "exit_code": code}})
    add("event_msg", {"type": "item_completed", "item": {"type": "FileChange", "status": "completed",
                                                          "changes": {"src.py": {"type": "update"}}}})
    usage = dict(input_tokens=28000, output_tokens=500, cached_input_tokens=10000,
                 reasoning_output_tokens=100, total_tokens=28500)
    add("token_usage_record", {"turn_token_usage": usage})
    add("event_msg", {"type": "token_count", "info": {"model_context_window": 475000,
                                                     "last_token_usage": {"input_tokens": 28500}},
                      "rate_limits": {"primary": {"used_percent": 17}, "secondary": {"used_percent": 14}}})
    add("future_event", {"type": "unknown"})
    add("event_msg", {"type": "token_count", "info": {"model_context_window": 475000,
                                                     "last_token_usage": {"input_tokens": 20000}},
                      "rate_limits": {"primary": {"used_percent": 12}}})
    add("response_item", {"type": "reasoning", "summary": [{"type": "summary_text", "text": "Checked the parser."}]
                          if reasoning else [], "encrypted_content": "ciphertext"})
    add("response_item", {"type": "message", "role": "assistant", "phase": "final_answer",
                          "content": [{"type": "output_text", "text": "Full <final> message\nRESULT: blocked"}]},
        "13:46:31")
    add("event_msg", {"type": "task_complete", "duration_ms": 20765}, "13:46:31")
    path.write_text("".join(json.dumps(event) + "\n" for event in events))
    return path


class TestCodexRunUsage(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(config, "RUNS", self.root, create=True))
        self.where = self.root / "worktree"
        self.run_row = dict(session=USAGE_SESSION, at="2026-12-20T13:46:34+00:00", seconds=342.2)

    def read(self):
        return "\n".join(runner.codex_run_usage(self.where, self.run_row))

    def test_missing_and_torn_rollout(self):
        self.assertEqual(self.read(), "Codex session file missing or unreadable")
        path = write_usage_rollout(self.root, self.where)
        before = self.read()
        with path.open("a") as f:
            f.write('{"timestamp":')
        self.assertEqual(self.read(), before)
        for fact in USAGE_FACTS:
            self.assertIn(fact, before)

    def test_empty_reasoning(self):
        write_usage_rollout(self.root, self.where, reasoning=False)
        self.assertIn("no reasoning text recorded", self.read())
        self.assertNotIn("ciphertext", self.read())

    def test_resumed_turn_uses_its_own_events(self):
        path = write_usage_rollout(self.root, self.where)
        before = self.read()
        with path.open("a") as f:
            for time, kind, payload in (
                    ("13:50:00", "event_msg", {"type": "task_started", "turn_id": "second"}),
                    ("13:50:02", "event_msg", {"type": "token_count", "info": {"last_token_usage": {"input_tokens": 7}}}),
                    ("13:50:03", "event_msg", {"type": "task_complete", "duration_ms": 3000,
                                               "last_agent_message": "Second answer"})):
                f.write(json.dumps(dict(timestamp=f"2026-12-20T{time}Z", type=kind, payload=payload)) + "\n")
        self.assertEqual(self.read(), before)
        self.run_row.update(at="2026-12-20T13:50:04+00:00", seconds=5)
        after = self.read()
        for fact in ("turn 3.0s", "tool calls 0", "tokens in 7", "no reasoning text recorded", "Second answer"):
            self.assertIn(fact, after)
        self.assertNotIn("Full <final> message", after)


def windows():
    return {name: {"used": 10, "reset": time.time() + span}
            for name, span in budget_rules.SPANS.items()}


class TestRunner(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cwd = Path(tmp.name)
        self.log = self.cwd / "run.json"
        self.enterContext(patch.object(config, "RUNS", self.cwd, create=True))
        fake_lookups(self)
        self.read_windows = runner.usage_windows
        self.enterContext(patch.object(runner, "usage_windows", return_value=windows()))

    def test_helper_preserves_rolling_cap_refusal(self):
        # A missing reset time does not change the reason for refusal.
        for cli in ("claude", "codex"):
            for reset in (None, 123456):
                with self.subTest(cli=cli, reset=reset), \
                        patch.object(budget_rules, "cap_state", return_value={"ok": False, "frees": reset}), \
                        patch.object(budget_rules, "cap_line", return_value="rolling cap exhausted"), \
                        patch.object(runner, "_helper") as model_call, \
                        patch.object(runner, "resolve", return_value=runner.Route(cli, "test")):
                    result = runner.helper("prompt", runner.Route(cli, "test"), 1, 30)
                    self.assertIsInstance(result.refusal, budget_rules.CapExhausted)
                    with self.assertRaises(grade.CapExhausted) as caught:
                        grade.call("prompt", "test", 1)
                    self.assertIsInstance(caught.exception, SystemExit)
                    self.assertEqual(str(caught.exception),
                                     f"ergon grade: {f'[{cli.capitalize()} limited {reset}] ' if reset else ''}"
                                     "rolling cap exhausted; nothing written")
                    self.assertEqual(caught.exception.__cause__.resets_at, reset)
                    model_call.assert_not_called()

    def test_window_call_names_the_launched_model_else_the_reported_one(self):  # T-820
        from ergon import history

        def call(role, prompt, cwd, timeout, log, **kwargs):
            log.write_text(json.dumps({"result": "ok", "modelUsage": {"claude-fable-5-2": {}, "claude-haiku-5-5": {}}}))
            return runner.Result(text="ok")

        with patch.object(runner, "_agent", side_effect=call):
            # a subagent's model in modelUsage never takes the call's points
            for agent, model in (({"model": "sonnet"}, "claude-sonnet-5-5"), ({}, "claude-fable-5-2")):
                runner.agent("worker", "p", self.cwd, 30, self.log, budget=None, agents={"a": agent}, name="a")
                self.assertEqual({k: history.read()[-1][k] for k in ("task", "kind", "model")},
                                 {"task": None, "kind": "worker", "model": model})
        self.log.write_text("not JSON")
        self.assertIsNone(runner.reported_model(self.log))
        self.assertEqual(budget_rules.launched_model("codex", None), "unknown")

    def test_missing_usage_is_not_rolling_cap_exhaustion(self):
        with patch.object(runner, "usage_windows", return_value=None), \
                patch.object(runner, "_helper") as model_call:
            with self.assertRaises(SystemExit) as caught:
                grade.call("prompt", "test", 1)
            self.assertNotIsInstance(caught.exception, grade.CapExhausted)
            self.assertIn("reports no verified usage window", str(caught.exception))
            model_call.assert_not_called()

    def test_worker_effort_precedence_and_unfamiliar_models(self):
        for cli, model in (("claude", "claude-sonnet-5-5"), ("codex", "gpt-6.2-sol")):
            for task_level, tier_level, expected in (
                    ("high", "medium", "high"), (None, "medium", "medium"), (None, None, None)):
                with self.subTest(cli=cli, task=task_level, tier=tier_level), patch.object(
                        config, "TIER_SETTINGS", {"medium": {"cli": cli, "model": model, "effort": tier_level}}):
                    base = runner.resolve("medium")
                    selected = runner.worker_effort(base, {"id": "T-001", "effort": task_level}, "sonnet")
                    self.assertEqual(selected.effort, expected)
                    self.assertIsNone(base.effort)
            route = runner.Route(cli, "unfamiliar")
            self.assertIsNone(runner.worker_effort(route, {}, "medium").effort)

    def test_both_adapters_refuse_unknown_models_and_unsupported_levels(self):
        lookup = {"claude": runner.CLAUDE_LOOKUP, "codex": runner.CODEX_LOOKUP}
        for cli, known in (("claude", "claude-sonnet-5-5"), ("codex", "gpt-6-luna")):
            for model, why in (("unfamiliar-model", "support is unknown"), ("nova", f"{lookup[cli]} lists no nova model"),
                               (known, "supported values are low, medium, high, xhigh, max")):
                with self.subTest(cli=cli, model=model), patch.object(config, "BUDGET_CAP", None), \
                        patch.object(runner, "run_proc") as run:
                    route = runner.Route(cli, model, "ultra", "T-001 effort")
                    result = runner.agent("worker", "work", self.cwd, 60, self.log, agents={}, name="worker",
                                          permission="auto", settings="{}", budget=None, route=route)
                    for text in (cli, model, why):
                        self.assertIn(text, result.failure)
                    run.assert_not_called()

    def test_effort_levels_come_from_the_cli_lookup(self):  # T-858
        lookup_cli(self, "claude", claude_reply(
            {"value": "opus", "resolvedModel": "claude-opus-9-1", "supportedEffortLevels": ["low", "deep"]},
            {"value": "fable", "resolvedModel": "claude-fable-9", "supportedEffortLevels": None}))
        self.assertEqual(runner.effort_levels(runner.Route("claude", "opus")), ("low", "deep"))
        self.assertEqual(runner.effort_levels(runner.Route("claude", "claude-opus-9-1")), ("low", "deep"))
        self.assertIsNone(runner.effort_levels(runner.Route("claude", "fable")))
        with patch.object(runner, "run_proc") as run:
            route = runner.Route("claude", "opus", "high", "T-001 effort")
            result = runner.agent("worker", "work", self.cwd, 60, self.log, agents={}, name="worker",
                                  permission="auto", settings="{}", budget=None, route=route)
        self.assertIn("model opus: supported values are low, deep", result.failure)
        run.assert_not_called()
        self.assertEqual(lookup_calls(self, "claude"), 1)  # one lookup is kept for the next calls

    def test_claude_explicit_effort_checks_applied_settings_and_repeats_the_flags(self):
        model = "claude-haiku-5-5"
        route = runner.Route("claude", model, "high", "[tiers.easy].effort")
        version = subprocess.CompletedProcess([], 0, runner.CLAUDE_EFFORT_VERSION, "")
        agents = {"worker": {"model": model}}
        for resume in (None, "old-session"):
            for applied in ("high", "low"):
                result = {"type": "control_response", "response": {
                    "subtype": "success", "request_id": "get_settings", "response": {
                        "served_settings_state": "ineligible",
                        "applied": {"apiProvider": "firstParty", "model": model, "effort": applied}}}}
                probe = subprocess.CompletedProcess([], 0, json.dumps(result), "")
                with self.subTest(resume=resume, applied=applied), patch.dict(os.environ, {}, clear=True), \
                        patch.object(runner.subprocess, "run", side_effect=[version, probe]) as preflight, \
                        patch.object(runner, "run_proc", return_value=('{"result":"done"}', "")) as run:
                    reply = runner.agent("worker", "work", self.cwd, 60, self.log, agents=agents, name="worker",
                                         permission="auto", settings="{}", budget=None, route=route, resume=resume)
                    requests = [json.loads(line)["request"]["subtype"]
                                for line in preflight.call_args.kwargs["input"].splitlines()]
                    self.assertEqual(requests, ["initialize", "get_settings"])
                    if applied == "low":
                        self.assertIn("applied different model or effort", reply.failure)
                        run.assert_not_called()
                    else:
                        command = run.call_args.args[0]
                        self.assertEqual(command[command.index("--effort") + 1], "high")
                        self.assertEqual("--resume" in command, resume is not None)
                        self.assertEqual(reply.metadata["effective_effort"], "high")

    def test_claude_effort_accepts_the_minimum_version_and_every_later_one(self):
        model = "claude-haiku-5-5"
        route = runner.Route("claude", model, "high", "[tiers.easy].effort")

        def check(version, applied="high"):
            reply = {"response": {"subtype": "success", "request_id": "get_settings", "response": {
                "served_settings_state": "ineligible",
                "applied": {"apiProvider": "firstParty", "model": model, "effort": applied}}}}
            calls = [subprocess.CompletedProcess([], 0, text, "") for text in (version + "\n", json.dumps(reply))]
            with patch.dict(os.environ, {}, clear=True), \
                    patch.object(runner.subprocess, "run", side_effect=calls) as run:
                try:
                    return runner._claude_effort_args(route, self.cwd, ["claude"], None), run.call_count
                except runner.EffortError as error:
                    return str(error), run.call_count

        for number in ("2.1.352", "2.1.353", "2.1.1000", "2.2.0", "3.0.0"):
            with self.subTest(number=number):
                self.assertEqual(check(f"{number} (Claude Code)"), (["--model", model, "--effort", "high"], 2))
                refusal, _ = check(f"{number} (Claude Code)", applied="low")
                self.assertIn("applied different model or effort", refusal)
        for version in ("2.1.351 (Claude Code)", "2.1.352-beta.1 (Claude Code)", "Claude Code", "2.1", ""):
            with self.subTest(version=version):
                refusal, calls = check(version)
                self.assertIn("requires 2.1.352 (Claude Code) or later", refusal)
                self.assertEqual(calls, 1)

    def test_codex_catalog_and_effective_effort_check(self):
        catalog = Path(__file__).parent / "fixtures/codex/models.json"
        levels = {model["slug"]: tuple(level["effort"] for level in model["supported_reasoning_levels"])
                  for model in json.loads(catalog.read_text())["models"]}
        lookup_cli(self, "codex", catalog.read_text())
        self.assertEqual({slug: runner.model_info("codex", slug)[1] for slug in levels}, levels)
        self.assertEqual(lookup_calls(self, "codex"), 1)
        with patch.object(codex_worker, "_inspect", return_value=({"model": "gpt-6.2-sol",
                                                                 "model_reasoning_effort": "low"}, {})):
            route = runner.Route("codex", "gpt-6.2-sol", "medium", "T-001 effort")
            with self.assertRaisesRegex(codex_worker.PolicyError, "configuration overrides"):
                codex_worker.check_effort("codex", self.cwd, {}, route.model, route.effort,
                                          runner._codex_effort_args(route))

    def test_effort_brief_and_proposal_formats(self):
        brief = {"id": "T-001", "title": "Change a file", "tier": "easy"}
        for version in (1, 2):
            digest = tasks.brief_digest(brief, version)
            self.assertEqual(tasks.brief_digest(dict(brief, effort=""), version), digest)
            self.assertNotEqual(tasks.brief_digest(dict(brief, effort="low"), version), digest)
        self.assertEqual(fill.clean({"tier": "easy", "tier_why": "One file", "effort": "low"}, ["tier", "effort"])["effort"],
                         "low")
        self.assertIn("effort", breakdown.BLOCK_OPTIONAL)
        _, _, fields = found.parse_found("FOUND: Change a file — Improve copy\nEFFORT: low\nTIER: easy")[0]
        self.assertEqual((fields["tier"], fields["effort"]), ("easy", "low"))

    def test_worker_fresh_and_resumed(self):
        with patch.object(config, "HOME", self.cwd, create=True), patch.object(config, "COMPANIONS", [], create=True), \
                patch.object(worker, "_git_common_dir", return_value=self.cwd / ".git"):
            settings = worker.worker_settings()
            self.assertEqual(json.loads(settings)["sandbox"], worker.worker_sandbox())
            self.assertIn("hook guard --worker", settings)
        agents = {"task-medium": {"model": "sonnet"}}
        out = json.dumps(dict(result="done", session_id="sid", total_cost_usd=0.25))
        for resume, flag in ((None, "--session-id"), ("sid", "--resume")):
            with patch.object(runner.uuid, "uuid4", return_value="sid"), \
                    patch.object(runner, "run_proc", return_value=(out, "")) as run:
                result = runner.agent("worker", "prompt", self.cwd, 60, self.log, agents=agents, name="task-medium",
                                      permission="auto", settings=settings, budget=2, resume=resume)
            launched = {"task-medium": {"model": "claude-sonnet-5-5"}}
            run.assert_called_once_with(["claude", "-p", "--agents", json.dumps(launched), "--agent", "task-medium",
                                         "--permission-mode", "auto", "--settings", settings, "--strict-mcp-config",
                                         "--output-format", "json", flag, "sid", "prompt"],
                                        self.cwd, 60)
            self.assertEqual((result.text, result.cost, result.session), ("done", 0.25, "sid"))
            self.assertEqual(self.log.read_text(), out)

    def test_review(self):
        agents = {"task-review": {"model": "opus"}}
        with patch.object(runner, "run_proc", return_value=("{}", "")) as run:
            runner.agent("reviewer", "review", self.cwd, 120, self.log, agents=agents, name="task-review",
                         permission="dontAsk", settings="{}", budget=1)
        launched = {"task-review": {"model": "claude-opus-5-5"}}  # the CLI's lookup names the alias
        run.assert_called_once_with(["claude", "-p", "--agents", json.dumps(launched), "--agent", "task-review",
                                     "--permission-mode", "dontAsk", "--settings", "{}", "--output-format", "json",
                                     "review"], self.cwd, 120)

    def test_no_tools(self):
        reply = subprocess.CompletedProcess([], 0, '{"result":"ok"}', "")
        with patch.object(runner, "available", return_value=True), \
                patch.object(runner, "run_helper", return_value=reply) as run:
            self.assertEqual(runner.helper("prompt", "sonnet", 3, 90).text, "ok")
        self.assertEqual(run.call_args.args[0], ["claude", "-p", "--model", "claude-sonnet-5-5", "--tools", "",
                                                 "--output-format", "json"])
        self.assertEqual(run.call_args.kwargs["input"], "prompt")
        self.assertFalse(Path(run.call_args.kwargs["cwd"]).exists())

    def test_a_kill_ends_a_running_helper_and_refuses_the_next(self):
        ready = self.cwd / "ready"
        cmd = ["/bin/sh", "-c", f"touch '{ready}'; exec sleep 60"]

        def kill():
            while not ready.exists():
                time.sleep(0.02)
            runner.kill_workers()
        with patch.object(runner, "KILL_ALL", threading.Event()):
            killer = threading.Thread(target=kill)
            killer.start()
            with self.assertRaises(runner.Killed):
                runner.run_helper(cmd, input="", timeout=30, cwd=self.cwd)
            killer.join()
            self.assertFalse(runner.PROCS)
            with patch.object(runner.subprocess, "Popen") as start, patch.object(runner, "usage_windows") as windows:
                with self.assertRaises(runner.Killed):
                    runner.run_helper(cmd, input="", timeout=30, cwd=self.cwd)
                for route in ("sonnet", runner.Route("codex", "gpt-6.2-sol")):
                    self.assertTrue(runner.helper("prompt", route, None, 60).killed)
            start.assert_not_called()
            windows.assert_not_called()

    def test_a_helper_that_times_out_is_killed(self):
        with self.assertRaises(subprocess.TimeoutExpired):
            runner.run_helper(["/bin/sh", "-c", "sleep 60"], input="", timeout=0.2, cwd=self.cwd)
        self.assertFalse(runner.PROCS)

    def test_codex_project_calls_refuse_before_launch(self):
        route = runner.Route("codex", None)
        sandbox = {"filesystem": {"allowWrite": [], "denyRead": [], "denyWrite": []}}
        self.enterContext(patch.object(worker, "worker_sandbox", return_value=sandbox))
        with patch.object(config, "BUDGET_CAP", None), patch.object(runner, "run_proc") as run, \
                patch.object(config, "HOME", self.cwd, create=True), \
                patch.object(gitops, "git", return_value=self.cwd / ".git"), \
                patch.object(config, "RUNS", self.cwd / "runs", create=True), patch.object(codex, "text") as request, \
                patch.object(codex_worker, "prepare", side_effect=codex_worker.PolicyError("untrusted hook")):
            # the reviewer is a read-only role (T-879): the reader's profile check refuses it
            result = runner.agent("reviewer", "prompt", self.cwd, 60, self.log, agents={}, name="reviewer",
                                  permission="never", settings="{}", budget=None, route=route)
            self.assertIn("read-only helper launch refused: untrusted hook", result.failure)
            self.assertTrue(result.invalid)
            self.assertEqual(json.loads(self.log.read_text())["error"], result.failure)
            other = runner.agent("other", "prompt", self.cwd, 60, self.log, agents={}, name="other",
                                 permission="never", settings="{}", budget=None, route=route)
            self.assertIn("read-only tool allowlist", other.failure)
            project = runner.helper("prompt", route, None, 60, read_only_in=self.cwd)
            self.assertIn("read-only helper launch refused: untrusted hook", project.failure)
        run.assert_not_called()
        request.assert_not_called()

    def test_codex_reader_checks_the_profile_before_exec(self):
        route = runner.Route("codex", "reader-model")
        sandbox = {"filesystem": {"allowWrite": [], "denyRead": [], "denyWrite": []}}
        self.enterContext(patch.object(worker, "worker_sandbox", return_value=sandbox))
        with patch.object(config, "BUDGET_CAP", None), patch.object(config, "RUNS", self.cwd / "runs", create=True), \
                patch.object(config, "HOME", self.cwd, create=True), \
                patch.object(gitops, "git", return_value=self.cwd / ".git"), \
                patch.object(codex_worker, "prepare", return_value=("codex", {})) as prepare, \
                patch.object(runner, "run_proc", return_value=("", "")) as run:
            runner.helper("read project", route, None, 60, read_only_in=self.cwd)
        self.assertTrue(prepare.call_args.kwargs["read_only"])
        self.assertEqual(run.call_args.args[0], [
            "codex", "exec", "--json", "--ephemeral", "--strict-config", "--ignore-rules",
            "-C", str(self.cwd.resolve()), "--model", "reader-model", "--", "read project",
        ])

    def test_codex_reader_refuses_a_worktree_whose_git_file_names_another_repository(self):
        # T-893: the worker can rewrite its worktree's .git file, so the reader checks the common
        # directory against the main checkout's before it grants read on it.
        def git(*args, cwd):
            subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd,
                           check=True, capture_output=True)
        main, other, wt = self.cwd / "main", self.cwd / "other", self.cwd / "wt"
        for repo in (main, other):
            repo.mkdir()
            git("init", "-q", cwd=repo)
            git("commit", "-q", "--allow-empty", "-m", "init", cwd=repo)
        git("worktree", "add", "-q", "-b", "task/T-001", str(wt), cwd=main)
        route = runner.Route("codex", "reader-model")
        sandbox = {"filesystem": {"allowWrite": [], "denyRead": [], "denyWrite": []}}
        self.enterContext(patch.object(worker, "worker_sandbox", return_value=sandbox))
        self.enterContext(patch.object(config, "HOME", main, create=True))
        self.enterContext(patch.object(config, "BUDGET_CAP", None))
        with patch.object(codex_worker, "prepare", return_value=("codex", {})) as prepare, \
                patch.object(runner, "run_proc", return_value=("", "")) as run:
            result = runner.agent("reviewer", "review", wt, 60, self.log, agents={}, name="task-review",
                                  permission="dontAsk", settings="{}", budget=None, route=route)
        run.assert_called_once()  # a sound worktree launches, with read on the main common directory only
        self.assertEqual(prepare.call_args.args[3], [(str((main / ".git").resolve()),) * 2])
        (wt / ".git").write_text(f"gitdir: {other / '.git'}\n")
        for call in (lambda: runner.agent("reviewer", "review", wt, 60, self.log, agents={}, name="task-review",
                                          permission="dontAsk", settings="{}", budget=None, route=route),
                     lambda: runner.helper("read project", route, None, 60, read_only_in=wt)):
            with self.subTest(call=call), patch.object(codex_worker, "prepare") as prepare, \
                    patch.object(runner, "run_proc") as run:
                result = call()
                self.assertIn("read-only helper launch refused: the worktree does not belong", result.failure)
                self.assertTrue(result.invalid)
                prepare.assert_not_called()
                run.assert_not_called()

    def test_project_helpers_launch_a_fake_codex_with_a_read_only_policy(self):
        binary = self.cwd / "codex"
        binary.write_text(f"#!{sys.executable}\n" + r"""
import json
import os
from pathlib import Path
import sys
import tomllib

home = Path(os.environ["CODEX_HOME"])
settings = tomllib.loads((home / "config.toml").read_text())
profile = settings["permissions"][settings["default_permissions"]]
assert "write" not in profile["filesystem"].values()
assert profile["network"]["enabled"] is False
hook = json.loads((home / "hooks.json").read_text())["hooks"]["PreToolUse"][0]["hooks"][0]
assert hook["command"].endswith(" --read-only") and hook["onFailure"] == "block"
assert sys.argv[1] == "exec"
print(json.dumps({"type": "thread.started", "thread_id": "12345678-1234-1234-1234-123456789abc"}))
print(json.dumps({"type": "item.completed",
                  "item": {"type": "agent_message", "phase": "final_answer", "text": sys.argv[-1]}}))
print(json.dumps({"type": "turn.completed"}))
""")
        binary.chmod(0o755)
        runs = self.cwd / "runs"
        common = self.cwd / ".git"
        tiers = {tier: {"cli": "codex", "model": "fixture-model"} for tier in ("medium", "hard")}

        def prepare(home, cwd, sandbox, git_dirs, *, read_only):
            settings, hooks = codex_worker.policy(home, cwd, sandbox, git_dirs, read_only=read_only)
            home = Path(home)
            (home / "config.toml").write_text(settings)
            (home / "hooks.json").write_text(json.dumps(hooks))
            return str(binary), {**os.environ, "CODEX_HOME": str(home)}

        sandbox = {"filesystem": {"allowWrite": [], "denyRead": [], "denyWrite": []}}
        self.enterContext(patch.object(worker, "worker_sandbox", return_value=sandbox))
        with patch.dict(os.environ, {"PATH": str(self.cwd)}), patch.object(config, "TIER_SETTINGS", tiers), \
                patch.object(config, "HOME", self.cwd, create=True), patch.object(config, "STATE", self.cwd / ".ergon/tasks", create=True), \
                patch.object(config, "BUDGET_CAP", None), patch.object(config, "RUNS", runs, create=True), \
                patch.object(gitops, "git", return_value=common), patch.object(codex_worker, "prepare", side_effect=prepare):
            self.assertFalse(runner.available())
            for role in ("fill", "diagram"):
                with self.subTest(role=role):
                    result = grade.call(role, None, None, role, read_only_in=self.cwd)
                    self.assertEqual(result["result"], role)
            self.assertEqual(runner.READ_ONLY_ROLES, ("breakdown", "diagnose", "verifier", "reviewer"))
            for role in runner.READ_ONLY_ROLES:
                with self.subTest(role=role):
                    result = runner.agent(role, role, self.cwd, 60, self.log, agents={}, name=role,
                                          permission="dontAsk", settings="{}", budget=None, route=runner.resolve("hard"))
                    self.assertEqual(result.text.strip(), role, result.failure)

    def test_codex_worker_config_holds_the_compaction_threshold(self):
        project = self.cwd / "project"
        common = project / ".git"
        sandbox = {"filesystem": {"allowWrite": [str(project)], "denyWrite": [], "denyRead": []}}
        with patch.object(config, "HOME", project, create=True), patch.object(config, "STATE", project / ".ergon/tasks", create=True):
            for value, expected in ((None, 150000), (90000, 90000), (0, None)):
                with self.subTest(value=value), patch.object(config, "CODEX_COMPACT_TOKENS", value or (0 if value == 0 else 150000)):
                    declared, _ = codex_worker.policy(self.cwd / "settings", project, sandbox, [(common, common)], read_only=True)
                    active = tomllib.loads(declared)
                    self.assertEqual(active.get("model_auto_compact_token_limit"), expected)
                    codex_worker._check_settings(active, declared)
                    if expected:
                        active["model_auto_compact_token_limit"] = 1
                        with self.assertRaisesRegex(codex_worker.PolicyError, "model_auto_compact_token_limit"):
                            codex_worker._check_settings(active, declared)

    def test_codex_reader_profile_grants_no_writes(self):
        project = self.cwd / "project"
        home = self.cwd / "settings"
        common = project / ".git"
        sandbox = {"filesystem": {"allowWrite": [str(project)], "denyWrite": [], "denyRead": []}}
        with patch.object(config, "HOME", project, create=True), \
                patch.object(config, "STATE", project / ".ergon/tasks", create=True):
            declared, hooks = codex_worker.policy(home, project, sandbox, [(common, common)], read_only=True)
        active = tomllib.loads(declared)
        codex_worker._check_settings(active, declared)
        profile = active["permissions"][codex_worker.PROFILE]
        self.assertNotIn("extends", profile)
        self.assertNotIn("write", profile["filesystem"].values())
        self.assertFalse(profile["network"]["enabled"])
        hook = hooks["hooks"]["PreToolUse"][0]["hooks"][0]
        self.assertTrue(hook["command"].endswith(" --read-only"))
        self.assertEqual(hook["onFailure"], "block")

    def test_codex_reader_profile_grants_the_active_developer_directory(self):
        project = self.cwd / "project"
        home = self.cwd / "settings"
        host = self.cwd / "host-codex"
        developer = self.cwd / "Developer" / "CommandLineTools"
        developer.mkdir(parents=True)
        common = project / ".git"
        sandbox = {"filesystem": {"allowWrite": [str(project)], "denyWrite": [], "denyRead": []},
                   "network": {"allowedDomains": []}}
        select = ["/usr/bin/xcode-select", "--print-path"]
        shell_path = os.environ.get("PATH", os.defpath)
        with patch.object(config, "HOME", project, create=True), \
                patch.object(config, "STATE", project / ".ergon/tasks", create=True), \
                patch.dict(os.environ, {"CODEX_HOME": str(host), "DEVELOPER_DIR": str(self.cwd)}), \
                patch.object(codex_worker.platform, "system", return_value="Darwin"), \
                patch.object(codex_worker.subprocess, "run") as run:
            for selected in (developer, developer / "missing", None):
                with self.subTest(selected=selected):
                    run.reset_mock()
                    run.return_value = subprocess.CompletedProcess(select, 0, f"{selected}\n", "")
                    run.side_effect = None if selected else subprocess.CalledProcessError(1, select)
                    declared, _ = codex_worker.policy(home, project, sandbox, [(common, common)], read_only=True)
                    active = tomllib.loads(declared)
                    filesystem = active["permissions"][codex_worker.PROFILE]["filesystem"]
                    self.assertEqual(filesystem.get(str(developer.resolve())), "read" if selected == developer else None)
                    self.assertNotIn(str(developer.parent.resolve()), filesystem)
                    self.assertNotIn(str(Path.home()), filesystem)
                    self.assertNotIn("write", filesystem.values())
                    self.assertEqual(filesystem[str(home.resolve())], "deny")
                    self.assertEqual(filesystem[str(host.resolve())], "deny")
                    self.assertEqual(filesystem[str(host.resolve() / "auth.json")], "deny")
                    env = active["shell_environment_policy"]["set"]
                    expected_path = os.pathsep.join((str(developer.resolve() / "usr/bin"), shell_path))
                    self.assertEqual(env["PATH"], expected_path if selected == developer else shell_path)
                    self.assertEqual(env["GIT_CONFIG_GLOBAL"], os.devnull)
                    self.assertEqual(env["GIT_OPTIONAL_LOCKS"], "0")
                    self.assertEqual(run.call_args.args[0], select)
                    self.assertNotIn("DEVELOPER_DIR", run.call_args.kwargs["env"])
            run.reset_mock()
            declared, _ = codex_worker.policy(home, project, sandbox, [(common, common / "worktrees" / "worker")])
            active = tomllib.loads(declared)
            filesystem = active["permissions"][codex_worker.PROFILE]["filesystem"]
            self.assertNotIn(str(developer.resolve()), filesystem)
            env = active["shell_environment_policy"]["set"]
            self.assertEqual(env["PATH"], shell_path)
            self.assertNotIn("GIT_CONFIG_GLOBAL", env)
            self.assertNotIn("GIT_OPTIONAL_LOCKS", env)
            run.assert_not_called()

    def test_codex_worker_checks_the_policy_before_fresh_and_resumed_calls(self):
        session = "12345678-1234-1234-1234-123456789abc"
        events = [
            {"type": "thread.started", "thread_id": session},
            {"type": "item.completed", "item": {
                "type": "agent_message", "phase": "final_answer", "text": "RESULT: done",
            }},
            {"type": "turn.completed"},
        ]
        out = "\n".join(map(json.dumps, events))
        route = runner.Route("codex", None)
        agent = {"worker": {"prompt": "Do the task."}}
        env = {"AI_AGENT": "1"}
        with patch.object(config, "BUDGET_CAP", None), patch.object(config, "RUNS", self.cwd, create=True), \
                patch.object(config, "HOME", self.cwd, create=True), \
                patch.object(config, "COMPANIONS", [], create=True), patch.object(gitops, "git", return_value="/lab/git"), \
                patch.object(worker, "worker_sandbox", return_value={}), patch.object(runner, "run_proc") as run, \
                patch.object(codex_worker, "prepare") as prepare, \
                patch.object(codex_worker, "policy_hash", return_value="worker-policy"), \
                patch.object(codex_worker, "session_context") as context:
            context.return_value = {"configured_model": None, "model": "effective",
                                    "policy_hash": "worker-policy"}
            for resume in (None, session):
                with self.subTest(resume=resume):
                    prepare.side_effect = codex_worker.PolicyError("untrusted hook")
                    result = runner.agent("worker", "prompt", self.cwd, 60, self.log, agents=agent, name="worker",
                                          permission="never", settings="{}", budget=None, route=route,
                                          resume=resume)
                    self.assertIn("untrusted hook", result.failure)
                    run.assert_not_called()
                    prepare.side_effect = None
                    prepare.return_value = ("/lab/codex", env)
                    run.return_value = (out, "")
                    result = runner.agent("worker", "prompt", self.cwd, 60, self.log, agents=agent, name="worker",
                                          permission="never", settings="{}", budget=None, route=route,
                                          resume=resume)
                    cmd = run.call_args.args[0]
                    self.assertEqual("resume" in cmd, bool(resume))
                    if resume:
                        self.assertEqual(cmd[cmd.index("--model") + 1], "effective")
                    else:
                        self.assertNotIn("--model", cmd)
                    self.assertIn("--strict-config", cmd)
                    self.assertIn("Tracker state is read-only", cmd[-1])
                    self.assertIs(run.call_args.kwargs["isolated_env"], env)
                    self.assertEqual((result.text, result.session, result.cost), ("RESULT: done", session, None))
                    run.reset_mock()
        self.assertEqual(prepare.call_count, 4)

    def test_codex_worker_jsonl_keeps_unicode_line_separators_in_records(self):
        session = "12345678-1234-1234-1234-123456789abc"
        events = [
            {"type": "thread.started", "thread_id": session},
            {"type": "item.completed", "item": {"type": "command_execution",
                                                "aggregated_output": "before\u2028after"}},
            {"type": "item.completed", "item": {"type": "agent_message", "phase": "final_answer",
                                                "text": "RESULT: done"}},
            {"type": "turn.completed"},
        ]
        out = "\n".join(json.dumps(event, ensure_ascii=False) for event in events) + "\n"
        result = runner._codex_worker_result(out, "", None)
        self.assertEqual((result.text, result.session), ("RESULT: done", session))
        for broken in (out + "{", "\n".join(out.split("\n")[:-3]) + "\n"):
            with self.subTest(broken=broken):
                self.assertTrue(runner._codex_worker_result(broken, "", None).invalid)

    def test_codex_missing_login_refuses_before_worker_launch(self):
        route = runner.Route("codex", None)
        refusal = "Codex ChatGPT login missing: run `codex login`"
        with patch.object(config, "BUDGET_CAP", None), patch.object(config, "RUNS", self.cwd, create=True), \
                patch.object(config, "HOME", self.cwd, create=True), \
                patch.object(config, "COMPANIONS", [], create=True), patch.object(gitops, "git", return_value="/lab/git"), \
                patch.object(worker, "worker_sandbox", return_value={}), patch.object(runner, "run_proc") as run, \
                patch.object(codex_worker, "prepare", side_effect=codex_worker.PolicyError(refusal)):
            result = runner.agent("worker", "prompt", self.cwd, 60, self.log, agents={}, name="worker",
                                  permission="never", settings="{}", budget=None, route=route)
        self.assertIn(refusal, result.failure)
        self.assertNotIn("output was not JSONL", result.failure)
        run.assert_not_called()

    def cap_watch(self, shares=None):
        """A CapWatch on a fresh rollout, the function that adds an event to it, and the warnings."""
        rollout = self.cwd / "sessions/2026/12/18/rollout-x.jsonl"
        rollout.parent.mkdir(parents=True, exist_ok=True)

        def turn(primary, secondary=3, reset=18000, end="\n"):
            limits = primary and {
                "limit_id": "codex",
                "primary": {"used_percent": primary, "window_minutes": 300, "resets_at": reset},
                "secondary": {"used_percent": secondary, "window_minutes": 10080, "resets_at": 600000}}
            with rollout.open("a") as stream:
                stream.write(json.dumps({"type": "event_msg", "payload": {
                    "type": "token_count", "rate_limits": limits}}) + end)

        turn(1)  # an event of an earlier call in the same session: the watch must skip it
        warnings = []
        return codex_worker.CapWatch(self.cwd, shares or {"5h": 20, "7d": 20}, warnings.append), turn, warnings

    def test_cap_watch_counts_from_the_first_turn_of_the_call(self):
        watch, turn, warnings = self.cap_watch()
        self.assertFalse(watch.check())
        turn(19)
        turn(38)
        self.assertFalse(watch.check())
        turn(39, end="")  # a line that Codex has not finished
        self.assertFalse(watch.check())
        with next(self.cwd.glob("sessions/*/*/*/*.jsonl")).open("a") as stream:
            stream.write("\n")
        self.assertTrue(watch.check())
        self.assertEqual(watch.stop, {"window": "5h", "used": 20, "share": 20})
        self.assertEqual(warnings, [])

    def test_cap_watch_stops_on_either_window_and_counts_across_a_reset(self):
        watch, turn, _ = self.cap_watch({"5h": 20, "7d": 2})
        turn(19, secondary=3)
        turn(20, secondary=5)
        self.assertTrue(watch.check())
        self.assertEqual(watch.stop["window"], "7d")
        watch, turn, _ = self.cap_watch()
        turn(85)
        turn(95)
        turn(94, reset=18002)  # the same window: its reset time moves by a second or two
        turn(4, reset=36000)
        self.assertFalse(watch.check())
        turn(10, reset=36000)
        self.assertTrue(watch.check())
        self.assertEqual(watch.stop["used"], 20)

    def test_cap_watch_warns_once_and_never_stops_without_readings(self):
        for primary in (None, float("nan"), "high"):
            with self.subTest(primary=primary):
                watch, turn, warnings = self.cap_watch()
                turn(primary)
                turn(19)
                turn(99)
                self.assertFalse(watch.check())
                watch.finish()
                self.assertEqual(len(warnings), 1)
                self.assertIn("the mid-call stop is off for this call", warnings[0])
        watch, _, warnings = self.cap_watch()
        watch.finish()
        self.assertEqual(len(warnings), 1)
        self.assertIn("no token_count event", warnings[0])

    def test_run_proc_kills_the_worker_when_its_watch_says_so(self):
        with patch.object(runner, "WATCH_SECONDS", 0.2), patch.object(config, "HOME", self.cwd, create=True):
            start = time.monotonic()
            out, _ = runner.run_proc([sys.executable, "-c", "import time; print('hi', flush=True); time.sleep(30)"],
                                     self.cwd, 60, watch=lambda: time.monotonic() - start > 2)
            self.assertLess(time.monotonic() - start, 20)
            self.assertEqual(out, "hi\n")
            _, err = runner.run_proc([sys.executable, "-c", "import time; time.sleep(30)"], self.cwd, 1,
                                     watch=lambda: False)
            self.assertTrue(err.startswith("timed out"))

    def test_cap_stop_waits_until_the_cap_has_room(self):
        now = time.time()
        points = {"5h": 21, "7d": 2}
        budget_rules.record("stopped", provider="codex", ended=now, points=points)
        # Another dispatch started a call since then. Its reservation must not move the restart.
        budget_rules.record("later", provider="codex", pid=1, deadline=now + 60, points=points)
        result = runner._cap_stopped(runner.Result(session="s", failure="cut", invalid=True),
                                     {"window": "5h", "used": 20, "share": 20}, 20, None)
        self.assertEqual((result.session, result.invalid), ("s", False))
        self.assertAlmostEqual(result.limited["resets_at"], now + 5 * 3600, delta=1)

    def test_caps_refuse_missing_windows_before_transport(self):
        for provider in ("claude", "codex", "future"):
            route = runner.Route(provider, "test-model")
            with self.subTest(provider=provider), patch.object(runner, "usage_windows", return_value=None), \
                    patch.object(codex, "text") as request, patch.object(runner, "run_proc") as proc, \
                    patch.object(config, "HOME", self.cwd, create=True), patch.object(config, "COMPANIONS", [], create=True), \
                    patch.object(gitops, "git", return_value=str(self.cwd / ".git")), \
                    patch.object(worker, "worker_sandbox", return_value={}), \
                    patch.object(codex_worker, "prepare", return_value=("codex", {})), \
                    patch.object(codex_worker, "policy_hash", return_value="fixture"):
                result = runner.helper("prompt", route, 10, 60)
                self.assertIn("no verified usage window", result.failure)
                result = runner.agent("worker", "prompt", self.cwd, 60, self.log, agents={}, name="worker",
                                      permission="never", settings="{}", budget=10, route=route)
                self.assertIn("no verified usage window", result.failure)
                proc.assert_not_called()
                request.assert_not_called()

    def test_codex_recorded_windows(self):
        fixture = Path(__file__).parent / "fixtures/codex/rate-limits-0.178.0.json"
        observations = json.loads(fixture.read_text())["observations"]
        before, after, week = [runner.codex_windows(row["rate_limits"]) for row in observations[:3]]
        self.assertEqual(before["5h"], {"used": 52, "reset": 1797475398})
        self.assertEqual(after["5h"], {"used": 6, "reset": 1797494117})
        self.assertEqual(week["7d"], {"used": 0, "reset": 1798162092})
        for row in observations[3:]:
            self.assertIsNone(runner.codex_windows(row.get("rate_limits")))
        self.assertIsNone(runner.codex_windows({"primary": observations[0]["rate_limits"]["primary"]}))

    def test_snapshot_requires_fresh_complete_numeric_data(self):
        base = {name: {"usedPercent": 10, "windowDurationMins": minutes,
                       "resetsAt": time.time() + minutes * 60}
                for name, minutes in (("primary", 300), ("secondary", 10080))}
        for changes in ({"resetsAt": None}, {"resetsAt": time.time() - 1}, {"usedPercent": True},
                        {"usedPercent": float("nan")}, {"usedPercent": 101}, {"windowDurationMins": 60}):
            with self.subTest(changes=changes), patch.object(codex, "rate_limits", return_value={
                    **base, "primary": dict(base["primary"], **changes)}):
                self.assertIsNone(self.read_windows("codex"))
        with patch.object(codex, "rate_limits", return_value=base):
            self.assertEqual(self.read_windows("codex")["7d"]["used"], 10)

    def test_codex_does_not_inherit_a_claude_model(self):
        for tier, family, model in (("easy", "luna", "gpt-6-luna"), ("medium", "terra", "gpt-6.1-terra"),
                                    ("hard", "sol", "gpt-6.2-sol")):
            with self.subTest(tier=tier), patch.object(config, "TIER_SETTINGS", {tier: {"cli": "codex"}}):
                route = runner.resolve(tier, fallback="opus")
                self.assertEqual(route, runner.Route("codex", family))
                self.assertEqual(runner.route_fields(route), {"cli": "codex", "model": model})
                self.assertEqual(runner.resolve(tier, model="test-codex"), runner.Route("codex", "test-codex"))
            with patch.object(config, "TIER_SETTINGS", {tier: {"cli": "codex", "model": "configured"}}):
                self.assertEqual(runner.resolve(tier), runner.Route("codex", "configured"))

    def prepare_codex_worker(self, *, auth=True, login="Logged in using ChatGPT", read_only=False, hardlink=False,
                             version=codex_worker.VERSION, refusal=None):
        project = self.cwd / "project"
        project.mkdir(exist_ok=True)
        state = project / ".ergon/tasks"
        runs = self.cwd / "runs"
        home = runs / "worker"
        host = self.cwd / "host-codex"
        host.mkdir(exist_ok=True)
        if auth:
            (host / "auth.json").write_text("synthetic credential")
            if hardlink:
                os.link(host / "auth.json", self.cwd / "auth-copy")
        cwd = self.cwd / "worker"
        common = project / ".git"
        linked = common / "worktrees" / "worker"
        sandbox = {"filesystem": {"allowWrite": [str(cwd)], "denyWrite": [], "denyRead": []},
                   "network": {"allowedDomains": []}}
        binary = self.cwd / "codex"
        binary.write_text("")
        hook = {"trustStatus": "trusted", "currentHash": "sha256:test", "key": "hook-key"}

        def run(cmd, **kwargs):
            if cmd == ["/usr/bin/xcode-select", "--print-path"]:
                raise subprocess.CalledProcessError(1, cmd)
            if cmd[1:] == ["--version"]:
                return subprocess.CompletedProcess(cmd, 0, version + "\n", "")
            if cmd[1:] == ["login", "status"]:
                ok = login == "Logged in using ChatGPT"
                return subprocess.CompletedProcess(cmd, 0 if ok else 1, "", login)
            raise AssertionError(cmd)

        env = {"CODEX_HOME": str(host), "OPENAI_API_KEY": "synthetic", "CODEX_API_KEY": "synthetic"}
        with patch.dict(os.environ, env), \
                patch.object(config, "HOME", project, create=True), patch.object(config, "STATE", state, create=True), \
                patch.object(config, "RUNS", runs, create=True), \
                patch.object(codex_worker.platform, "system", return_value="Darwin"), \
                patch.object(codex_worker.platform, "machine", return_value="arm64"), \
                patch.object(codex_worker.shutil, "which", return_value=str(binary)), \
                patch.object(codex_worker.subprocess, "run", side_effect=run) as proc, \
                patch.object(codex_worker, "_inspect", return_value=({}, {})), \
                patch.object(codex_worker, "_check_settings", side_effect=refusal), \
                patch.object(codex_worker, "_expected_hook", return_value=hook):
            try:
                result = codex_worker.prepare(home, cwd, sandbox, [(common, linked)], read_only=read_only)
                error = None
            except codex_worker.PolicyError as caught:
                result, error = None, caught
        return result, error, home, host, proc

    def test_codex_worker_prepare_links_chatgpt_login_and_hides_credentials(self):
        prepared, error, home, host, proc = self.prepare_codex_worker()
        self.assertIsNone(error)
        binary, env = prepared
        source = host / "auth.json"
        target = home / "auth.json"
        self.assertTrue(target.is_symlink())
        self.assertEqual(target.resolve(), source.resolve())
        self.assertEqual((home / "auth.json").resolve(), source.resolve())
        self.assertNotIn("OPENAI_API_KEY", env)
        self.assertNotIn("CODEX_API_KEY", env)
        self.assertEqual(env["CODEX_HOME"], str(home.resolve()))
        login = [call.args[0] for call in proc.call_args_list if call.args[0][1:] == ["login", "status"]]
        self.assertEqual(len(login), 1)
        config_text = tomllib.loads((home / "config.toml").read_text())
        filesystem = config_text["permissions"][codex_worker.PROFILE]["filesystem"]
        self.assertEqual(filesystem[str(host.resolve())], "deny")
        self.assertEqual(filesystem[str((host / "auth.json").resolve())], "deny")
        self.assertEqual(filesystem[str(home.resolve())], "deny")

    def test_codex_worker_accepts_the_minimum_version_and_every_later_one(self):
        for version in CODEX_ACCEPTED:
            with self.subTest(version=version):
                prepared, error, home, _, _ = self.prepare_codex_worker(version=version)
                self.assertIsNone(error)
                tomllib.loads((home / "config.toml").read_text())
                prepared, error, *_ = self.prepare_codex_worker(
                    version=version, refusal=codex_worker.PolicyError("setting not applied"))
                self.assertIsNone(prepared)
                self.assertIn("setting not applied", str(error))
        for version in CODEX_REFUSED:
            with self.subTest(version=version):
                prepared, error, *_, proc = self.prepare_codex_worker(version=version)
                self.assertIsNone(prepared)
                self.assertIn("requires codex-cli 0.178.0 or later", str(error))
                proc.assert_called_once()

    def test_codex_session_does_not_resume_on_another_cli_version(self):
        def fingerprint(version):
            _, error, home, *_ = self.prepare_codex_worker(version=version)
            self.assertIsNone(error)
            return codex_worker.policy_hash(home)

        saved = fingerprint("codex-cli 0.178.0")
        self.assertEqual(fingerprint("codex-cli 0.178.0"), saved)
        for installed, resumes in (("codex-cli 0.178.0", True), ("codex-cli 0.179.0", False)):
            current = fingerprint(installed)
            with self.subTest(installed=installed), patch.object(config, "BUDGET_CAP", None), \
                    patch.object(config, "HOME", self.cwd, create=True), \
                    patch.object(config, "COMPANIONS", [], create=True), \
                    patch.object(gitops, "git", return_value="/lab/git"), \
                    patch.object(worker, "worker_sandbox", return_value={}), \
                    patch.object(codex_worker, "prepare", return_value=("codex", {})), \
                    patch.object(codex_worker, "policy_hash", return_value=current), \
                    patch.object(codex_worker, "session_context", return_value={
                        "configured_model": None, "model": "effective", "policy_hash": saved}), \
                    patch.object(runner, "run_proc", return_value=("", "")) as run:
                result = runner.agent("worker", "prompt", self.cwd, 60, self.log, agents={"worker": {"prompt": "x"}},
                                      name="worker", permission="never", settings="{}", budget=None,
                                      route=runner.Route("codex", None), resume="11111111-2222-4333-8444-555555555555")
                self.assertEqual(run.called, resumes)
                if not resumes:
                    self.assertIn("no longer matches the worker settings", result.failure)

    def test_codex_worker_sandbox_denies_the_linked_login(self):
        if (platform.system(), platform.machine()) != ("Darwin", "arm64"):
            self.skipTest("the Codex worker policy requires macOS arm64")
        binary = shutil.which("codex")
        if not binary:
            self.skipTest("Codex CLI is not installed")
        version = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=5)
        if not codex.meets_minimum(version.stdout, codex_worker.VERSION):
            self.skipTest(f"the Codex worker policy requires {codex_worker.VERSION} or later")
        if not has_repro_sandbox():
            self.skipTest("a seatbelt sandbox can't start here: it can't nest in a dispatched worker's (T-464). "
                          "The dispatcher's gates run outside that sandbox and still run this test")

        root = self.cwd.resolve()
        project, worker_dir = root / "project", root / "worker"
        home, host, vault = root / "isolated", root / "host-codex", root / "vault"
        for path in (project, worker_dir, home, host, vault):
            path.mkdir()
        secret = "synthetic credential material"
        credential = vault / "auth-target"
        credential.write_text(secret)
        (host / "auth.json").symlink_to(credential)
        (home / "auth.json").symlink_to(host / "auth.json")
        common, linked = root / "repo/.git", root / "repo/.git/worktrees/worker"
        sandbox = {"filesystem": {"allowWrite": [str(worker_dir)], "denyWrite": [], "denyRead": []},
                   "network": {"allowedDomains": []}}
        with patch.dict(os.environ, {"CODEX_HOME": str(host)}), \
                patch.object(config, "HOME", project, create=True), \
                patch.object(config, "STATE", project / ".ergon/tasks", create=True):
            settings, _ = codex_worker.policy(home, worker_dir, sandbox, [(common, linked)])
        (home / "config.toml").write_text(settings)

        command = f'cat "{host}/auth.json"; cat "{home}/auth.json"; cat "{credential}"; echo readable'
        env = {"PATH": os.environ.get("PATH", ""), "HOME": str(root), "TMPDIR": tempfile.gettempdir(),
               "CODEX_HOME": str(home)}
        probe = subprocess.run([binary, "sandbox", "-P", codex_worker.PROFILE, "--", "/bin/sh", "-c", command],
                               cwd=worker_dir, env=env, capture_output=True, text=True, timeout=20)
        output = probe.stdout + probe.stderr
        self.assertIn("readable", probe.stdout)
        self.assertIn(str(host / "auth.json"), probe.stderr)
        self.assertIn(str(home / "auth.json"), probe.stderr)
        self.assertIn(str(credential.resolve()), probe.stderr)
        self.assertNotIn(secret, output)

    def test_codex_reader_sandbox_runs_apple_git(self):
        if (platform.system(), platform.machine()) != ("Darwin", "arm64"):
            self.skipTest("the Codex reader policy requires macOS arm64")
        binary = shutil.which("codex")
        if not binary or not has_repro_sandbox():
            self.skipTest("the Codex CLI and a working seatbelt sandbox are required")
        version = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=5)
        if not codex.meets_minimum(version.stdout, codex_worker.VERSION):
            self.skipTest(f"the Codex reader policy requires {codex_worker.VERSION} or later")
        developer = codex_worker._active_developer_dir()
        if developer is None:
            self.skipTest("no active macOS developer directory")

        project, home, host = (self.cwd / name for name in ("project", "isolated", "host-codex"))
        for path in (project, home, host):
            path.mkdir()
        gitops.git("init", cwd=project)
        gitops.git("-c", "user.name=Tester", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false",
                   "commit", "--allow-empty", "-m", "reader fixture", cwd=project)
        common = project / ".git"
        sandbox = {"filesystem": {"allowWrite": [], "denyWrite": [], "denyRead": []}}
        with patch.dict(os.environ, {"CODEX_HOME": str(host), "PATH": "/usr/bin:/bin"}), \
                patch.object(config, "HOME", project, create=True), \
                patch.object(config, "STATE", project / ".ergon/tasks", create=True):
            settings, _ = codex_worker.policy(home, project, sandbox, [(common, common)], read_only=True)
        (home / "config.toml").write_text(settings)
        env = {"PATH": "/usr/bin:/bin", "HOME": str(self.cwd), "TMPDIR": tempfile.gettempdir(),
               "CODEX_HOME": str(home)}
        command = "command -v git && git status --short --branch && git log -1 --format=%s"
        probe = subprocess.run([binary, "sandbox", "-P", codex_worker.PROFILE, "--", "/bin/sh", "-c", command],
                               cwd=project, env=env, capture_output=True, text=True, timeout=20)
        self.assertEqual(probe.returncode, 0, probe.stdout + probe.stderr)
        self.assertEqual(probe.stdout.splitlines()[0], str(developer / "usr/bin" / "git"))
        self.assertIn("## ", probe.stdout)
        self.assertIn("reader fixture", probe.stdout)
        self.assertNotIn("xcrun", probe.stderr)

    def test_codex_reader_prepare_uses_the_same_login_bootstrap(self):
        prepared, error, home, host, proc = self.prepare_codex_worker(read_only=True)
        self.assertIsNone(error)
        self.assertTrue((home / "auth.json").is_symlink())
        self.assertEqual((home / "auth.json").resolve(), (host / "auth.json").resolve())
        config_text = tomllib.loads((home / "config.toml").read_text())
        filesystem = config_text["permissions"][codex_worker.PROFILE]["filesystem"]
        self.assertNotIn("write", filesystem.values())
        self.assertEqual(filesystem[str(host.resolve())], "deny")

    def test_codex_worker_prepare_refuses_a_missing_login_before_launch(self):
        prepared, error, home, host, proc = self.prepare_codex_worker(auth=False)
        self.assertIsNone(prepared)
        self.assertIn("Codex ChatGPT login missing: run `codex login`", str(error))
        self.assertFalse((home / "auth.json").exists())
        self.assertFalse((home / "auth.json").is_symlink())

    def test_codex_worker_prepare_refuses_a_login_that_is_not_chatgpt(self):
        prepared, error, home, host, proc = self.prepare_codex_worker(login="Not logged in")
        self.assertIsNone(prepared)
        self.assertIn("Codex ChatGPT login missing: run `codex login`", str(error))

    def test_codex_worker_prepare_refuses_a_hard_linked_login(self):
        prepared, error, home, host, proc = self.prepare_codex_worker(hardlink=True)
        self.assertIsNone(prepared)
        self.assertIn("the Codex auth file must not be hard-linked", str(error))
        self.assertFalse((home / "auth.json").exists())
        self.assertFalse((home / "auth.json").is_symlink())

    def test_codex_worker_policy_refuses_an_auth_target_inside_the_project(self):
        project = self.cwd / "project"
        host = self.cwd / "host-codex"
        for path in (project, host):
            path.mkdir()
        target = project / "auth-target"
        target.write_text("synthetic credential")
        (host / "auth.json").symlink_to(target)
        sandbox = {"filesystem": {"allowWrite": [], "denyWrite": [], "denyRead": []},
                   "network": {"allowedDomains": []}}
        with patch.dict(os.environ, {"CODEX_HOME": str(host)}), \
                patch.object(config, "HOME", project, create=True), \
                patch.object(config, "STATE", project / ".ergon/tasks", create=True), \
                self.assertRaisesRegex(codex_worker.PolicyError, "auth file must stay outside the project"):
            codex_worker.policy(self.cwd / "isolated", self.cwd / "worker", sandbox,
                                [(project / ".git", project / ".git/worktrees/worker")])

    def test_codex_worker_preflight_detects_an_effective_override(self):
        root = self.cwd.resolve()
        common = root / "repo/.git"
        linked = common / "worktrees/worker"
        state = root / "repo/state"
        home = state / "runtime/codex"
        sandbox = {"filesystem": {"allowWrite": [str(common)], "denyWrite": [str(common / "config")],
                                  "denyRead": ["~/.ssh"]},
                   "network": {"allowedDomains": ["pypi.org"]}}
        with patch.object(config, "STATE", state, create=True), \
                patch.object(config, "HOME", common.parent, create=True):
            declared, _ = codex_worker.policy(home, self.cwd / "worker", sandbox, [(common, linked)])
        active = tomllib.loads(declared)
        codex_worker._check_settings(active, declared)
        fs = active["permissions"][codex_worker.PROFILE]["filesystem"]
        self.assertEqual(fs[str(common)], "read")
        self.assertEqual(fs[str(linked)], "write")
        self.assertEqual(fs[str(linked / "config.worktree")], "read")
        self.assertEqual(fs[str(state)], "read")
        self.assertEqual(fs[str(home)], "deny")
        for table, key, value, message in (
            ("features", "network_proxy", False, "network_proxy"),
            ("shell_environment_policy", "set", {}, "agent marker"),
            ("permissions", codex_worker.PROFILE, {**active["permissions"][codex_worker.PROFILE],
                                                    "network": {"enabled": True}}, "filesystem and network"),
        ):
            with self.subTest(key=key), patch.dict(active[table], {key: value}):
                with self.assertRaisesRegex(codex_worker.PolicyError, message):
                    codex_worker._check_settings(active, declared)


def codex_completed(text, item_type="agent_message"):
    events = [
        {"type": "thread.started"}, {"type": "turn.started"},
        {"type": "item.completed", "item": {"type": item_type, "text": text, "phase": "final_answer"}},
        {"type": "turn.completed"},
    ]
    return subprocess.CompletedProcess([], 0, "\n".join(map(json.dumps, events)), "")


def mock_text_cli(case):
    proc = Mock()
    for target, key, value in (
        (codex.platform, "system", lambda: "Darwin"),
        (codex.platform, "machine", lambda: "arm64"),
        (codex.shutil, "which", lambda _: "/bin/codex"),
        (codex.subprocess, "run", proc),
        (runner, "run_helper", proc),
    ):
        context = patch.object(target, key, value)
        context.start()
        case.addCleanup(context.stop)
    env = patch.dict(os.environ, {"HOME": "/fixture-home"}, clear=True)
    env.start()
    case.addCleanup(env.stop)
    return proc


CODEX_FIXTURES = Path(__file__).parent / "fixtures/codex"
# The models with a passing verdict: gpt-6.2-sol from T-750 and each "Pass" row from T-856.
PROVEN_MODELS = ("gpt-6.2-sol", *re.findall(r"^\| `([^`]+)` \| Pass \|", (
    CODEX_FIXTURES / "zero-tool-models.md").read_text(), re.M))


def catalog_fixture(model):
    """The T-750 or T-856 catalog that proved `model`."""
    name = "zero-tool-catalog.json" if model == "gpt-6.2-sol" else f"zero-tool-catalog-{model}.json"
    return CODEX_FIXTURES / name


def cli_results(reply, version="codex-cli 0.179.0"):
    return [
        subprocess.CompletedProcess([], 0, version + "\n", ""),
        subprocess.CompletedProcess([], 0, "", "Logged in using ChatGPT\n"),
        reply,
    ]


class TestGateProcess(unittest.TestCase):
    """T-901: the three gate callers end the gate's whole process group, and a gate that
    kill_workers() ended or refused raises Killed: no exit code reaches them, and no row is written."""
    CHILD = "sleep 60 & echo $! > child.tmp; mv child.tmp child; echo before; wait"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cwd = Path(tmp.name).resolve()
        self.t = {"id": "T-001"}
        for target, key, value in (
                (config, "HOME", self.cwd), (config, "RUNS", self.cwd / "runs"),
                (runner, "KILL_ALL", threading.Event()), (history, "record", Mock()),
                (worker, "gate_cmds", lambda t: [("runtime", self.cmd)]),
                (harden, "scratch_tree", lambda *a: contextlib.nullcontext(self.cwd))):
            self.enterContext(patch.object(target, key, value, create=True))
        self.cmd = self.CHILD

    def callers(self):
        """(name, a call of the gate), each on a fresh KILL_ALL and with no child yet."""
        for name, call in (
                ("_run_gate", lambda: weakening._run_gate(self.t, self.cwd, "runtime", self.cmd, None)),
                ("base_gate_log", lambda: found.base_gate_log(self.t, "verify (runtime gate)", "main")),
                ("proof_run", lambda: harden.proof_run(self.cwd, self.cmd, self.cwd / "proof.log", "proof"))):
            with self.subTest(name):
                (self.cwd / "child").unlink(missing_ok=True)
                history.record.reset_mock()
                runner.KILL_ALL.clear()
                yield name, call

    def started(self):
        deadline = time.monotonic() + 30
        while not (self.cwd / "child").exists():
            self.assertLess(time.monotonic(), deadline, "the gate never started its child")
            time.sleep(0.02)

    def assert_child_gone(self):
        child, deadline = int((self.cwd / "child").read_text()), time.monotonic() + 5
        with self.assertRaises(ProcessLookupError):
            while time.monotonic() < deadline:  # a killed child is a zombie until init reaps it
                os.kill(child, 0)
                time.sleep(0.02)
        self.assertFalse(runner.PROCS)
        self.assertEqual(list(runner.procs_dir().glob("*")), [])

    def test_a_timeout_ends_the_gate_and_its_child(self):
        with patch.object(worker, "VERIFY_TIMEOUT", 2):
            for name, call in self.callers():
                got = call()
                self.assert_child_gone()
                if name == "_run_gate":
                    self.assertIn("timed out: before |  | timed out after 0 min", got)
                    row = history.record.call_args
                    self.assertEqual((row.args[0], row.kwargs["ok"], row.kwargs["exit"]), ("verify", False, None))
                    self.assertEqual(row.kwargs["log"].read_text(), "before\n\ntimed out after 0 min\n")
                elif name == "base_gate_log":
                    self.assertEqual(got, ("runtime", f"`{self.cmd}` timed out after 0 min"))
                else:
                    self.assertIsNone(got)
                    self.assertIn("exit None\ntimed out after 0 min\n", (self.cwd / "proof.log").read_text())

    def test_kill_workers_ends_a_gate_and_its_child_and_refuses_the_next(self):
        def kill():
            self.started()
            runner.kill_workers()
        for _, call in self.callers():
            killer = threading.Thread(target=kill)
            killer.start()
            with self.assertRaises(runner.Killed):
                call()
            killer.join()
            self.assert_child_gone()
            with patch.object(runner.subprocess, "Popen") as start, self.assertRaises(runner.Killed):
                call()
            start.assert_not_called()
            history.record.assert_not_called()

    def test_a_ctrl_c_ends_the_gate_and_its_child(self):
        def interrupted(p, *args, **kwargs):
            self.started()
            raise KeyboardInterrupt
        for _, call in self.callers():
            with patch.object(subprocess.Popen, "communicate", interrupted), self.assertRaises(KeyboardInterrupt):
                call()
            self.assert_child_gone()
            history.record.assert_not_called()

    def test_no_exit_code_is_a_verdict_once_kill_workers_ran(self):
        # A shell can outlive its killed child and exit 0: that is no pass.
        self.cmd = "touch child; while ! test -e go; do sleep 0.02; done; exit 0"

        def kill():
            self.started()
            runner.KILL_ALL.set()
            (self.cwd / "go").touch()
        killer = threading.Thread(target=kill)
        killer.start()
        with self.assertRaises(runner.Killed):
            runner.run_gate(self.cmd, shell=True, cwd=self.cwd, timeout=30)
        killer.join()

    def test_a_killed_base_gate_refuses_no_retry(self):
        # The diagnosis ends with nothing written, so the next dispatch runs it again.
        runner.KILL_ALL.set()
        with self.assertRaises(runner.Killed):
            diagnose.gate_check(self.t, {"gate": "runtime"}, "main")

    def test_proof_run_keeps_wrap_and_env(self):
        log = self.cwd / "proof.log"
        code = harden.proof_run(self.cwd, "echo $WRAPPED $GIVEN $HOME; exit 3", log, "proof",
                                ["/usr/bin/env", "WRAPPED=yes"], {"GIVEN": "too"})
        self.assertEqual(code, 3)
        self.assertEqual(log.read_text(), "===== proof: exit 3\nyes too\n\n")


class TestCodexHelperCLI(unittest.TestCase):
    def setUp(self):
        fake_lookups(self)

    def test_text_helpers_launch_with_only_codex_on_path(self):
        # Compute the reset times once. A 5-hour boundary that passes during the test would otherwise
        # move resetsAt, and budget.consumption would read the move as a reset and charge 100%.
        now = int(time.time())
        resets = {minutes: (now // (minutes * 60) + 1) * minutes * 60 for minutes in (300, 10080)}
        with tempfile.TemporaryDirectory() as folder:
            binary = Path(folder) / "codex"
            binary.write_text(f"#!{sys.executable}\nRESETS = {resets!r}\n" + r"""
import json
from pathlib import Path
import sys

args = sys.argv[1:]
if args == ["--version"]:
    print("codex-cli 0.179.0")
elif args == ["login", "status"]:
    print("Logged in using ChatGPT")
elif args == ["app-server"]:
    for line in sys.stdin:
        request = json.loads(line)
        result = {}
        if request["method"] == "account/rateLimits/read":
            result = {"rateLimits": {name: {"usedPercent": 10, "windowDurationMins": minutes,
                                          "resetsAt": RESETS[minutes]}
                                     for name, minutes in (("primary", 300), ("secondary", 10080))}}
        print(json.dumps({"id": request["id"], "result": result}), flush=True)
else:
    assert args[0] == "exec"
    assert not list(Path.cwd().iterdir())
    assert args[args.index("-s") + 1] == "read-only"
    assert "mcp_servers={}" in args
    assert "shell_tool" in args and "web_search=\"disabled\"" in args
    assert args[-2:] == ["--", "-"]
    model = args[args.index("-m") + 1]
    catalog = next(arg.split("=", 1)[1] for arg in args if arg.startswith("model_catalog_json="))
    entries = json.loads(Path(json.loads(catalog)).read_text())["models"]
    assert [entry["slug"] for entry in entries] == [model]
    reply = {"prompt": sys.stdin.read(), "model": model}
    print(json.dumps({"type": "item.completed",
                      "item": {"type": "agent_message", "text": json.dumps(reply)}}))
    print(json.dumps({"type": "turn.completed"}))
""")
            binary.chmod(0o755)
            # No tier names a model, so each call uses the newest proven model of its tier's family.
            # T-856 proved both, so arch runs on gpt-6.1-terra and intent on gpt-6-luna. No lookup runs.
            tiers = {tier: {"cli": "codex"} for tier in ("easy", "medium")}
            easy, medium = "gpt-6-luna", "gpt-6.1-terra"
            with patch.dict(os.environ, {"PATH": folder}), patch.object(config, "TIER_SETTINGS", tiers), \
                    patch.object(config, "BUDGET_CAP", None), patch.object(codex.platform, "system", return_value="Darwin"), \
                    patch.object(codex.platform, "machine", return_value="arm64"), \
                    patch.object(config, "RUNS", Path(folder), create=True):
                self.assertFalse(runner.available())
                for name in ("grade", "tag", "quiz", "restate", "mock", "arch", "learn", "narrow", "intent"):
                    with self.subTest(name=name):
                        reply = grade.call(name, None, None, name)
                        model = easy if name in ("intent", "restate") else medium
                        self.assertEqual(json.loads(reply["result"]), {"prompt": name, "model": model})
                self.assertEqual(tasks._claude_json("question"), {"prompt": "question", "model": easy})
                with patch.object(config, "ITEMS", Path(folder), create=True), \
                        patch.object(config, "EPICS", Path(folder), create=True), \
                        patch.object(tasks, "load", return_value={"E-001": {}}), \
                        patch.object(gitops, "journal_dir", return_value=Path(folder)), \
                        patch.object(gitops, "journal_inputs", return_value="journal fixture"):
                    journal = gitops.journal_entry("E-001")
                body = json.loads(json.loads(journal.read_text())["body"])
                self.assertIn("journal fixture", body["prompt"])
                self.assertEqual(body["model"], medium)


class TestCodexText(unittest.TestCase):
    def setUp(self):
        fake_lookups(self)
        self.enterContext(patch.object(config, "RUNS", Path(self.enterContext(tempfile.TemporaryDirectory())), create=True))
        self.enterContext(patch.object(runner, "usage_windows", return_value=windows()))
        self.proc = mock_text_cli(self)
        self.route = runner.Route("codex", "gpt-6.2-sol")
        cap = patch.object(config, "BUDGET_CAP", None)
        cap.start()
        self.addCleanup(cap.stop)

    def test_proven_models_match_the_report_and_each_catalog_matches_its_fixture(self):
        self.assertEqual(len(PROVEN_MODELS), 9)
        self.assertEqual(sorted(codex.CATALOGS), sorted(PROVEN_MODELS))
        for model, (minimum, digest, data) in codex.CATALOGS.items():
            with self.subTest(model=model):
                fixture = catalog_fixture(model).read_bytes()
                self.assertEqual(data, fixture)
                self.assertEqual(digest, hashlib.sha256(fixture).hexdigest())
                self.assertEqual([entry["slug"] for entry in json.loads(data)["models"]], [model])
                self.assertEqual(minimum, "codex-cli 0.178.0" if model == "gpt-6.2-sol" else "codex-cli 0.179.0")

    def test_signed_in_helper_uses_the_proven_launch_settings(self):
        for model in PROVEN_MODELS:
            with self.subTest(model=model):
                self.check_launch_settings(model)

    def check_launch_settings(self, model):
        fixture = catalog_fixture(model)
        route = runner.Route("codex", model)

        def launch(cmd, **options):
            if "exec" not in cmd:
                return checks.pop(0)
            self.assertEqual(list(options["cwd"].iterdir()), [])
            catalog = json.loads(next(arg.split("=", 1)[1] for arg in cmd if arg.startswith("model_catalog_json=")))
            self.assertEqual(Path(catalog).read_bytes(), fixture.read_bytes())
            self.assertEqual(cmd[1:cmd.index("--disable")], [
                "exec", "--json", "--ephemeral", "--ignore-user-config", "--ignore-rules",
                "--skip-git-repo-check", "-s", "read-only", "-C", str(options["cwd"]), "-m", model,
                "-c", 'approval_policy="never"', "-c", 'web_search="disabled"', "-c", "mcp_servers={}",
                "-c", "tools.experimental_request_user_input={enabled=false}",
                "-c", f"model_catalog_json={json.dumps(catalog)}",
            ])
            features = [cmd[index + 1] for index, arg in enumerate(cmd) if arg == "--disable"]
            self.assertEqual(features, [
                "shell_tool", "unified_exec", "hooks", "apps", "plugins", "remote_plugin",
                "multi_agent", "multi_agent_v2", "default_mode_request_user_input", "send_async_message",
                "tool_suggest", "image_generation", "view_image", "browser_use", "computer_use",
                "code_mode", "code_mode_host", "js_repl", "memories", "goals",
            ])
            self.assertEqual(cmd[-2:], ["--", "-"])
            self.assertEqual(options["input"], "prompt")
            self.assertEqual(options["env"], {"HOME": "/fixture-home"})
            return reply

        *checks, reply = cli_results(codex_completed(f"done by {model}"))
        self.proc.side_effect = launch
        result = runner.helper("prompt", route, None, 45)
        self.assertEqual(result.text, f"done by {model}")
        self.assertIsNone(result.session)

        checks[:] = cli_results(reply)[:2]
        with patch.dict(os.environ, dict.fromkeys(
                ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL", "CODEX_BASE_URL"), "ignored")):
            self.assertEqual(runner.helper("prompt", route, None, 45).text, f"done by {model}")

    def test_models_proven_on_a_later_cli_refuse_older_ones_before_exec(self):
        for model in PROVEN_MODELS[1:]:
            with self.subTest(model=model):
                self.proc.reset_mock()
                self.proc.side_effect = cli_results(codex_completed("done"), "codex-cli 0.178.0")
                result = runner.helper("prompt", runner.Route("codex", model), None, 45)
                self.assertIn(f"settings for {model} require codex-cli 0.179.0 or later", result.failure)
                self.proc.assert_called_once()

    def test_unverified_host_refuses_before_cli(self):
        with patch.object(codex.platform, "machine", return_value="x86_64"):
            result = runner.helper("prompt", self.route, None, 45)
        self.assertIn("macOS arm64", result.failure)
        self.proc.assert_not_called()

    def test_helper_and_usage_reading_accept_the_minimum_version_and_every_later_one(self):
        limits = {"primary": {"usedPercent": 10}}
        for output in CODEX_ACCEPTED + CODEX_REFUSED:
            version = subprocess.CompletedProcess([], 0, output + "\n", "")
            accepted = output in CODEX_ACCEPTED
            with self.subTest(output=output), patch.object(codex_worker, "_request",
                                                           return_value=({"rateLimits": limits},)):
                self.proc.reset_mock()
                self.proc.side_effect = [version, *cli_results(codex_completed("done"))[1:]]
                result = runner.helper("prompt", self.route, None, 45)
                if accepted:
                    self.assertEqual(result.text, "done")
                else:
                    self.assertIn("settings for gpt-6.2-sol require codex-cli 0.178.0 or later", result.failure)
                    self.proc.assert_called_once()
                self.proc.side_effect = [version, cli_results(None)[1]]
                self.assertEqual(codex.rate_limits("codex", {}), limits if accepted else None)

    def test_unverified_catalog_refuses_before_exec(self):
        self.proc.return_value = cli_results(None)[0]
        for model in PROVEN_MODELS:
            minimum, digest, data = codex.CATALOGS[model]
            # One changed byte, then a catalog that holds another proven model's entry.
            for changed in (data.replace(b"[]", b"[ ]", 1), codex.CATALOGS[PROVEN_MODELS[model == "gpt-6.2-sol"]][2]):
                with self.subTest(model=model, changed=changed[:40]), \
                        patch.dict(codex.CATALOGS, {model: (minimum, digest, changed)}):
                    self.assertNotEqual(changed, data)
                    self.proc.reset_mock()
                    result = runner.helper("prompt", runner.Route("codex", model), None, 45)
                    self.assertIn("catalog failed verification", result.failure)
                    self.proc.assert_called_once()

    def test_unverified_model_refuses_before_cli(self):
        proven = ", ".join(sorted(PROVEN_MODELS))
        for model in ("other", "gpt-6.2-sol-preview", "GPT-6-LUNA", None):
            with self.subTest(model=model):
                result = runner.helper("prompt", runner.Route("codex", model), None, 45)
                self.assertIn(f"refuses the unproven model {model}; proven models: {proven}", result.failure)
                self.proc.assert_not_called()

    def test_api_login_refuses_before_exec(self):
        self.proc.side_effect = [cli_results(None)[0], subprocess.CompletedProcess([], 0, "", "Logged in using API key")]
        result = runner.helper("prompt", self.route, None, 45)
        self.assertIn("sign in to Codex with ChatGPT", result.failure)
        self.assertEqual(self.proc.call_count, 2)

    def test_tool_items_reject_the_reply(self):
        for kind in ("command_execution", "file_change", "mcp_tool_call", "web_search", "unknown"):
            with self.subTest(kind=kind):
                self.proc.side_effect = cli_results(codex_completed("done", kind))
                result = runner.helper("prompt", self.route, None, 45)
                self.assertIn("tool call or unknown output", result.failure)
                self.assertFalse(result.text)


# A fake `claude` for a worker launch with effort: --version, then the model lookup and the settings
# probe on stream-json input. The probe reports the --model and --effort it was given as applied.
EFFORT_CLAUDE = r'''
args = sys.argv[1:]
if args == ["--version"]:
    print("2.1.356 (Claude Code)")
    sys.exit()
model = args[args.index("--model") + 1] if "--model" in args else None
effort = args[args.index("--effort") + 1] if "--effort" in args else None
for line in sys.stdin:
    name = json.loads(line)["request_id"]
    body = {"models": MODELS} if name == "initialize" else {
        "served_settings_state": "ineligible", "applied": {"apiProvider": "firstParty", "model": model, "effort": effort}}
    print(json.dumps({"type": "control_response", "response": {"subtype": "success", "request_id": name, "response": body}}))
'''


class TestDefaultFakeClaude(unittest.TestCase):
    def test_a_test_process_with_no_fake_of_its_own_never_reaches_a_real_claude(self):  # T-917
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # Stands in for the real CLI: it is on PATH before the process loads the shared test setup.
        reached = Path(tmp.name) / "reached"
        claude = Path(tmp.name) / "claude"
        claude.write_text(f"#!/bin/sh\necho called >> '{reached}'\nexit 1\n")
        claude.chmod(0o755)
        tests = Path(__file__).resolve().parent
        ask = (f"import sys; sys.path.insert(0, {str(tests.parent)!r})\n"
               "from ergon import runner\n"
               "print(runner._claude_models()['opus'][0], flush=True)\n")
        # The process asks itself, then through a child, which inherits PATH as a test's CLI run does.
        code = (f"import sys; sys.path.insert(0, {str(tests)!r})\n"
                f"import subprocess, test_ergon\n{ask}"
                f"subprocess.run([sys.executable, '-c', {ask!r}], check=True)\n")
        r = subprocess.run([sys.executable, "-c", code], cwd=tmp.name, capture_output=True, text=True,
                           env={**os.environ, "PATH": f"{tmp.name}{os.pathsep}{os.environ['PATH']}"})
        self.assertFalse(reached.exists(), "the lookup reached the claude that stands in for the real one")
        self.assertEqual((r.returncode, r.stdout.split()), (0, ["claude-opus-5-5"] * 2), r.stderr)


class TestModelLookup(unittest.TestCase):
    """T-858: each tier names a family, and the provider's own CLI names its newest model."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cwd = Path(tmp.name)
        self.log = self.cwd / "run.json"
        fake_lookups(self)
        self.enterContext(patch.object(config, "RUNS", self.cwd, create=True))
        self.enterContext(patch.object(config, "BUDGET_CAP", None))
        self.enterContext(patch.object(config, "TIER_SETTINGS", {}))
        self.enterContext(patch.object(config, "MODELS", {"claude": {}, "codex": {}}))
        self.enterContext(patch.object(runner, "usage_windows", return_value=windows()))

    def rows(self):
        from ergon import history
        return [row for row in history.read() if row["event"] == "window_call"]

    def test_a_hard_claude_worker_with_effort_launches_the_model_the_cli_lists_for_opus(self):
        models = [{"value": "opus", "resolvedModel": "claude-opus-9-1", "supportedEffortLevels": ["low", "high"]}]
        lookup_cli(self, "claude", None, code=f"MODELS = {models!r}\n" + EFFORT_CLAUDE)
        route = runner.worker_effort(runner.resolve("hard", fallback="opus"), {"id": "T-001", "effort": "high"}, "hard")
        self.assertEqual((route.model, route.effort), ("claude-opus-9-1", "high"))
        agents = {"task-hard": {"model": "opus"}}
        with patch.object(runner, "run_proc", return_value=('{"result": "RESULT: done"}', "")) as run:
            result = runner.agent("worker", "work", self.cwd, 60, self.log, agents=agents, name="task-hard",
                                  permission="auto", settings="{}", budget=None, route=route)
        self.assertIsNone(result.failure)
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[cmd.index("--model") + 1], "claude-opus-9-1")
        self.assertEqual(json.loads(cmd[cmd.index("--agents") + 1]), {"task-hard": {"model": "claude-opus-9-1"}})
        self.assertEqual([row["model"] for row in self.rows()], ["claude-opus-9-1"] * 2)
        self.assertEqual(runner.route_fields(runner.resolve("hard")), {"cli": "claude", "model": "claude-opus-9-1"})

    def test_a_failed_claude_lookup_launches_the_alias_without_effort_and_refuses_effort(self):
        lookup_cli(self, "claude", "not a reply\n")
        out = json.dumps({"result": "RESULT: done", "modelUsage": {"claude-opus-9-2": {}}})
        agents = {"task-hard": {"model": "opus"}}
        with patch.object(runner, "run_proc", return_value=(out, "")) as run:
            for effort in (None, "high"):
                route = runner.worker_effort(runner.resolve("hard", fallback="opus"),
                                             {"id": "T-001", "effort": effort}, "hard")
                self.assertEqual(route.model, "opus")
                result = runner.agent("worker", "work", self.cwd, 60, self.log, agents=agents, name="task-hard",
                                      permission="auto", settings="{}", budget=None, route=route)
                if effort is None:
                    cmd = run.call_args.args[0]
                    self.assertEqual(json.loads(cmd[cmd.index("--agents") + 1]), agents)
                    self.assertNotIn("--model", cmd)
                    # the start row cannot name a model yet; the end row names the one the CLI reports
                    self.assertEqual([row["model"] for row in self.rows()], ["unknown", "claude-opus-9-2"])
                    run.reset_mock()
                else:
                    self.assertIn(f"{runner.CLAUDE_LOOKUP} failed", result.failure)
                    run.assert_not_called()
        self.assertGreaterEqual(lookup_calls(self, "claude"), 3)  # a failed lookup is never kept

    def test_a_lookup_is_kept_for_at_most_an_hour(self):
        lookup_cli(self, "codex", codex_reply(("gpt-6.2-sol", "list", ["low"])))
        start = time.monotonic()
        for offset, calls in ((0, 1), (3599, 1), (3600, 2)):
            with self.subTest(offset=offset), patch.object(runner.time, "monotonic", return_value=start + offset):
                self.assertEqual(runner.model_info("codex", "sol"), ("gpt-6.2-sol", ("low",)))
                self.assertEqual(lookup_calls(self, "codex"), calls)

    def codex_launch(self, route):
        """Launch a Codex worker with its policy checks mocked. Returns the command or the failure."""
        out = json.dumps({"type": "turn.completed"})
        with patch.object(config, "HOME", self.cwd, create=True), patch.object(config, "COMPANIONS", [], create=True), \
                patch.object(gitops, "git", return_value="/lab/git"), patch.object(worker, "worker_sandbox", return_value={}), \
                patch.object(runner, "run_proc", return_value=(out, "")) as run, \
                patch.object(codex_worker, "prepare", return_value=("/lab/codex", {})), \
                patch.object(codex_worker, "policy_hash", return_value="worker-policy"):
            result = runner.agent("worker", "prompt", self.cwd, 60, self.log, agents={"w": {"prompt": "Work."}},
                                  name="w", permission="never", settings="{}", budget=None, route=route)
        return run.call_args.args[0] if run.called else result.failure

    def test_a_new_codex_release_moves_the_worker_but_not_a_text_only_call(self):
        levels = ["low", "medium", "high"]
        lookup_cli(self, "codex", codex_reply(("gpt-6.2-sol", "list", levels), ("gpt-6.3-sol", "list", levels),
                                              ("gpt-6.4-sol", "hide", levels), ("gpt-6.3-astra", "list", levels),
                                              ("gpt-6.10-astra", "hide", levels), ("gpt-6.2-astra", "list", levels)))
        self.enterContext(patch.object(config, "TIER_SETTINGS", {"hard": {"cli": "codex"}}))
        route = runner.worker_effort(runner.resolve("hard"), {"id": "T-001"}, "hard")
        self.assertEqual(route.model, "gpt-6.3-sol")  # the hidden gpt-6.4-sol is never picked
        cmd = self.codex_launch(runner.resolve("hard"))
        self.assertEqual(cmd[cmd.index("--model") + 1], "gpt-6.3-sol")
        self.assertEqual(self.rows()[-1]["model"], "gpt-6.3-sol")
        with patch.object(codex, "text", return_value="ok") as text:
            self.assertEqual(runner.helper("prompt", runner.resolve("hard"), None, 60).text, "ok")
        self.assertEqual(text.call_args.args[1], "gpt-6.2-sol")  # the newest model with zero-tool proof
        self.assertEqual(self.rows()[-1]["model"], "gpt-6.2-sol")
        unproven = runner.helper("prompt", runner.Route("codex", "nova"), None, 60)  # no proven nova model
        self.assertIn("refuses the unproven model nova", unproven.failure)
        for name, model in (("astra", "gpt-6.3-astra"), ("gpt-6.2-astra", "gpt-6.2-astra"),
                            ("gpt-7-unlisted", "gpt-7-unlisted")):
            with self.subTest(name=name), patch.object(config, "MODELS", {"claude": {}, "codex": {"hard": name}}):
                self.assertEqual(runner.resolve("hard", fallback="opus"), runner.Route("codex", name))
                self.assertEqual(runner.route_fields(runner.resolve("hard")), {"cli": "codex", "model": model})
        self.assertEqual(lookup_calls(self, "codex"), 1)

    def test_a_failed_codex_lookup_refuses_the_call_and_names_the_lookup(self):
        lookup_cli(self, "codex", "not JSON")
        self.enterContext(patch.object(config, "TIER_SETTINGS", {"hard": {"cli": "codex"}}))
        self.assertEqual(runner.route_fields(runner.resolve("hard")), {"cli": "codex", "model": "sol"})
        failure = self.codex_launch(runner.resolve("hard"))
        self.assertEqual(failure, f'cli = "codex" worker launch refused: {runner.CODEX_LOOKUP} failed')
        reader = runner.helper("prompt", runner.resolve("hard"), None, 60, read_only_in=self.cwd)
        self.assertIn(f"{runner.CODEX_LOOKUP} failed", reader.failure)

    def test_the_first_model_setting_given_wins(self):
        agents_file = "opus"  # the model: line of agents/task-hard.md
        cases = ((dict(model="cli"), {"model": "table"}, {"hard": "models"}, "cli"),
                 ({}, {"model": "table"}, {"hard": "models"}, "table"),
                 ({}, {}, {"hard": "fable"}, "fable"),
                 ({}, {}, {}, agents_file))
        for explicit, table, models, expected in cases:
            with self.subTest(expected=expected), patch.object(config, "TIER_SETTINGS", {"hard": table}), \
                    patch.object(config, "MODELS", {"claude": models, "codex": {}}):
                self.assertEqual(runner.resolve("hard", fallback=agents_file, **explicit).model, expected)
        self.assertEqual(runner.resolve("hard").model, "opus")  # the built-in family

    def test_models_claude_moves_the_hard_worker_off_the_agent_file_model(self):
        self.enterContext(patch.object(config, "AGENT_DIRS", (config.PLUGIN_AGENTS,), create=True))
        self.enterContext(patch.object(config, "MODELS", {"claude": {"hard": "fable"}, "codex": {}}))
        self.assertEqual(tasks.parse(config.PLUGIN_AGENTS / "task-hard.md")["model"], "opus")
        agents = worker.worker_agents()
        self.assertEqual(agents["task-hard"]["model"], "fable")
        self.assertEqual(worker.worker_route("hard", agents, {"id": "T-001"}).model, "claude-fable-5-5")

    def test_each_bundled_worker_agent_names_its_tier_family(self):
        for tier, family in runner.FAMILIES["claude"].items():
            with self.subTest(tier=tier):
                self.assertEqual(tasks.parse(config.PLUGIN_AGENTS / f"task-{tier}.md")["model"], family)


class TestChooser(unittest.TestCase):
    """T-859: with two providers listed, choose() picks the candidate with the most room."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cwd = Path(tmp.name)
        fake_lookups(self)
        self.installed, self.signed_out = {"claude", "codex"}, None
        self.readings = {"claude": (10, 10), "codex": (10, 10)}  # used points: (5h, 7d)
        for name, value in (("RUNS", self.cwd), ("PROVIDERS", ["claude", "codex"]), ("BUDGET_CAP", config.CAP_OFF),
                            ("BUDGET_ERROR", None), ("TIER_SETTINGS", {}), ("CFG", {}),
                            ("MODELS", {"claude": {}, "codex": {}})):
            self.enterContext(patch.object(config, name, value, create=True))
        self.enterContext(patch.object(runner.shutil, "which",
                                       lambda name: f"/lab/{name}" if name in self.installed else None))
        self.enterContext(patch.object(codex, "login_problem", lambda: self.signed_out))
        self.enterContext(patch.object(codex, "_version", return_value="codex-cli 0.179.0"))
        self.enterContext(patch.object(codex.platform, "system", return_value="Darwin"))
        self.enterContext(patch.object(codex.platform, "machine", return_value="arm64"))
        self.reads = self.enterContext(patch.object(runner, "usage_windows", side_effect=self.read))

    def read(self, provider, timeout=None, **options):
        return {name: {"used": used, "reset": time.time() + span}
                for (name, span), used in zip(budget_rules.SPANS.items(), self.readings[provider])}

    def choose(self, tier="hard", call="worker", **kwargs):
        if call == "worker":
            kwargs.setdefault("permission", "auto")
        return runner.choose(tier, call, **kwargs)

    def running(self, provider, pid=None, kind="worker"):
        from ergon import history
        history.record("window_call", call=f"{provider}-{pid}", provider=provider, kind=kind, started=time.time(),
                       pid=pid or os.getpid(), deadline=time.time() + 600, before=self.read(provider), points={})

    def test_the_weekly_window_decides_and_a_reading_is_kept(self):
        self.readings = {"claude": (10, 80), "codex": (50, 50)}  # room: claude 20, codex 50
        choice = self.choose()
        self.assertEqual((choice.route, choice.busy, choice.skipped), (runner.Route("codex", "sol"), False, {}))
        self.assertEqual(self.choose().route.cli, "codex")
        self.assertEqual(self.reads.call_count, 2)  # the second choice reuses the recorded readings
        with patch.object(time, "time", return_value=time.time() + budget_rules.READING_SECONDS):
            self.choose()
        self.assertEqual(self.reads.call_count, 4)  # a reading 10 minutes old is read again

    def test_a_provider_missing_or_signed_out_gives_way_with_its_reason(self):
        self.reads.side_effect = lambda provider, **_: None if provider == "claude" else self.read(provider)
        self.assertEqual(self.choose().skipped, {"claude": "claude reports no verified usage window"})
        self.reads.side_effect = self.read
        self.readings["claude"] = (90, 90)
        self.installed = {"claude"}
        choice = self.choose()
        self.assertEqual((choice.route.cli, choice.skipped), ("claude", {"codex": "codex is not on PATH"}))
        self.installed, self.signed_out = {"claude", "codex"}, "codex is not signed in with ChatGPT"
        self.assertEqual(self.choose().skipped, {"codex": "codex is not signed in with ChatGPT"})
        self.readings["claude"] = (10, 10)
        self.installed, self.signed_out = {"codex"}, None
        self.assertEqual(self.choose().skipped, {"claude": "claude is not on PATH"})

    def test_a_text_call_needs_a_proven_codex_model_on_macos_arm64(self):
        self.readings["claude"] = (60, 60)  # Codex has more room in each case
        self.assertEqual(self.choose("hard", "text").route.cli, "codex")  # sol has zero-tool proof
        self.assertNotIn("gpt-9.9-nova", codex.CATALOGS)
        with patch.object(config, "MODELS", {"claude": {}, "codex": {"hard": "gpt-9.9-nova"}}):
            choice = self.choose("hard", "text")
            self.assertEqual(choice.route.cli, "claude")
            self.assertEqual(choice.skipped, {"codex": "the Codex model gpt-9.9-nova has no zero-tool proof"})
            self.assertEqual(self.choose("hard", "reader").route.cli, "codex")
        with patch.object(codex.platform, "system", return_value="Linux"):
            self.assertEqual(self.choose("hard", "text").skipped,
                             {"codex": "the zero-tool Codex CLI is verified only on macOS arm64"})
            self.assertEqual(self.choose("hard", "worker").route.cli, "codex")
        with patch.object(codex, "_version", return_value="codex-cli 0.178.5"):
            self.assertIn("require codex-cli 0.179.0", self.choose("easy", "text").skipped["codex"])
        self.assertEqual(self.choose("hard", "worker", permission="default").skipped,
                         {"codex": "codex cannot honor --permission-mode default"})

    def test_an_effort_only_one_provider_supports_selects_it(self):
        self.readings["codex"] = (60, 60)  # Claude has more room
        self.assertEqual(self.choose(effort="high").route.cli, "claude")
        choice = self.choose(effort="ultra")
        self.assertEqual(choice.route.cli, "codex")
        self.assertIn("claude-opus-5-5 does not support effort ultra", choice.skipped["claude"])
        self.readings["codex"] = (10, 10)
        self.assertEqual(self.choose("medium", effort="max").route.cli, "claude")  # list order on equal room

    def test_two_calls_that_start_together_go_to_different_providers_with_the_cap_off(self):
        first = self.choose()
        with budget_rules.reserve(first.route.cli, None, 60, kind="worker"):
            second = self.choose()
        self.assertEqual((first.route.cli, second.route.cli), ("claude", "codex"))

    def test_an_idle_provider_comes_before_a_busy_one_under_a_percentage_cap(self):
        self.enterContext(patch.object(config, "BUDGET_CAP", 20.0))
        self.readings["codex"] = (85, 10)  # room: claude 20, codex 15
        self.assertEqual(self.choose().route.cli, "claude")
        self.running("claude")
        choice = self.choose()
        self.assertEqual((choice.route.cli, choice.busy), ("codex", False))
        self.running("codex")
        choice = self.choose()  # every candidate is busy: the one with the most room, waited for
        self.assertEqual((choice.route.cli, choice.busy, choice.skipped), ("claude", True, {}))

    def test_a_crashed_call_leaves_its_provider_full_until_the_hold_expires(self):
        self.enterContext(patch.object(config, "BUDGET_CAP", 20.0))
        gone = subprocess.Popen([sys.executable, "-c", ""])
        gone.wait()
        self.running("claude", pid=gone.pid)
        choice = self.choose()
        self.assertEqual(choice.route.cli, "codex")
        self.assertIn("budget_cap 20% per window (claude", choice.skipped["claude"])

    def test_with_both_providers_busy_the_next_call_waits_and_then_runs(self):
        self.enterContext(patch.object(config, "BUDGET_CAP", 20.0))
        started, release, ran, errors = threading.Barrier(3), threading.Event(), [], []

        def hold(cli):
            try:
                with budget_rules.reserve(cli, None, 60, kind="worker"):
                    started.wait(10)
                    release.wait(10)
            except Exception as error:  # noqa: BLE001 - reported below
                errors.append(error)

        def call(cli):
            try:
                with budget_rules.reserve(cli, None, 60, kind="worker"):
                    ran.append(cli)
            except Exception as error:  # noqa: BLE001 - reported below
                errors.append(error)

        holders = [threading.Thread(target=hold, args=(cli,)) for cli in ("claude", "codex")]
        for thread in holders:
            thread.start()
        started.wait(10)
        choice = self.choose()
        self.assertTrue(choice.busy)
        waiter = threading.Thread(target=call, args=(choice.route.cli,))
        waiter.start()
        waiter.join(0.5)
        self.assertEqual(ran, [])  # it waits for the running call
        release.set()
        for thread in (*holders, waiter):
            thread.join(10)
        self.assertEqual((ran, errors), ([choice.route.cli], []))

    def test_with_no_candidate_the_error_names_each_listed_provider(self):
        self.installed = set()
        with self.assertRaises(runner.NoProvider) as caught:
            self.choose()
        self.assertEqual(caught.exception.reasons, {"claude": "claude is not on PATH", "codex": "codex is not on PATH"})
        self.assertIn("claude: claude is not on PATH; codex: codex is not on PATH", str(caught.exception))

    def test_pins_one_provider_and_an_explicit_model_skip_the_chooser(self):
        self.installed = set()  # the chooser would refuse both
        with patch.object(config, "TIER_SETTINGS", {"hard": {"cli": "codex", "model": "gpt-6.2-sol"}}):
            self.assertEqual(self.choose().route, runner.Route("codex", "gpt-6.2-sol"))
        self.assertEqual(self.choose(model="sol").route, runner.Route("codex", "sol"))
        self.assertEqual(runner.resolve("hard", model="claude-opus-5-5"), runner.Route("claude", "claude-opus-5-5"))
        with self.assertRaises(runner.NoProvider) as caught:
            runner.resolve("hard", model="gpt-9-nova")
        self.assertEqual(set(caught.exception.reasons), {"claude", "codex"})
        self.assertEqual(runner.resolve("hard"), runner.Route("claude", "opus"))  # the first listed
        with patch.object(config, "PROVIDERS", ["codex"]):
            self.assertEqual(self.choose().route, runner.Route("codex", "sol"))
            self.assertEqual(runner.resolve("hard", model="opus"), runner.Route("codex", "opus"))  # as today
