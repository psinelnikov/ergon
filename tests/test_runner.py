"""Headless command and result contracts."""
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ergon import budget as budget_rules
from ergon import codex, config, runner, worker


class TestRunner(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cwd = Path(tmp.name)
        self.log = self.cwd / "run.json"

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
            run.assert_called_once_with(["claude", "-p", "--agents", json.dumps(agents), "--agent", "task-medium",
                                         "--permission-mode", "auto", "--settings", settings, "--strict-mcp-config",
                                         "--output-format", "json", flag, "sid", "--max-budget-usd", "2", "prompt"],
                                        self.cwd, 60)
            self.assertEqual((result.text, result.cost, result.session), ("done", 0.25, "sid"))
            self.assertEqual(self.log.read_text(), out)

    def test_review(self):
        agents = {"task-review": {"model": "opus"}}
        with patch.object(runner, "run_proc", return_value=("{}", "")) as run:
            runner.agent("reviewer", "review", self.cwd, 120, self.log, agents=agents, name="task-review",
                         permission="dontAsk", settings="{}", budget=1)
        run.assert_called_once_with(["claude", "-p", "--agents", json.dumps(agents), "--agent", "task-review",
                                     "--permission-mode", "dontAsk", "--settings", "{}", "--output-format", "json",
                                     "--max-budget-usd", "1", "review"], self.cwd, 120)

    def test_no_tools(self):
        reply = subprocess.CompletedProcess([], 0, '{"result":"ok"}', "")
        with patch.object(runner, "available", return_value=True), \
                patch.object(runner.subprocess, "run", return_value=reply) as run:
            self.assertEqual(runner.helper("prompt", "sonnet", 3, 90).text, "ok")
        self.assertEqual(run.call_args.args[0], ["claude", "-p", "--model", "sonnet", "--tools", "",
                                                 "--output-format", "json", "--max-budget-usd", "3"])
        self.assertEqual(run.call_args.kwargs["input"], "prompt")
        self.assertFalse(Path(run.call_args.kwargs["cwd"]).exists())

    def test_codex_project_calls_refuse_before_launch(self):
        route = runner.Route("codex", None)
        with patch.object(config, "BUDGET_CAP", None), patch.object(runner, "run_proc") as run, \
                patch.object(codex, "text") as request:
            for role, expected in (("worker", "worker sandbox parity"), ("reviewer", "read-only tool allowlist")):
                for resume in (None, "saved-thread"):
                    with self.subTest(role=role, resume=resume):
                        result = runner.agent(role, "prompt", self.cwd, 60, self.log, agents={}, name=role,
                                              permission="never", settings="{}", budget=None, route=route,
                                              resume=resume)
                        self.assertIn(expected, result.failure)
                        self.assertTrue(result.invalid)
                        self.assertEqual(json.loads(self.log.read_text())["error"], result.failure)
            project = runner.helper("prompt", route, None, 60, read_only_in=self.cwd)
            self.assertIn("read-only tool allowlist", project.failure)
        run.assert_not_called()
        request.assert_not_called()

    def test_codex_caps_refuse_before_transport(self):
        route = runner.Route("codex", "test-codex")
        cases = (
            (2, (), None, "--budget"),
            (None, ("--budget-total", "--budget-pct"), None, "--budget-total, --budget-pct"),
            (None, (), {"amount": 200, "unit": "usd"}, "budget_cap"),
            (None, (), {"amount": 20, "unit": "pct"}, "budget_cap"),
        )
        for budget, caps, rolling, expected in cases:
            with self.subTest(cap=expected, rolling=rolling), patch.object(config, "BUDGET_CAP", rolling), \
                    patch.object(codex, "text") as request, patch.object(runner, "run_proc") as proc:
                result = runner.helper("prompt", route, budget, 60, cap_settings=caps)
                self.assertIn(expected, result.failure)
                self.assertIsNone(result.cost)
                result = runner.agent("worker", "prompt", self.cwd, 60, self.log, agents={}, name="worker",
                                      permission="never", settings="{}", budget=budget, route=route,
                                      cap_settings=caps, resume="saved-thread")
                self.assertIn(expected, result.failure)
                proc.assert_not_called()
                request.assert_not_called()

    def test_dispatch_cap_settings_name_watch_and_standing(self):
        cases = (
            ({"budget_total": 10, "budget_pct": 50}, ["--budget-total", "--budget-pct"]),
            ({"budget_total": 10, "watch": True, "budget": 1}, ["--budget-total", "--watch", "--budget"]),
            ({"standing_role": "loop", "watch": True}, ["[standing].budget"]),
        )
        for options, expected in cases:
            with self.subTest(options=options):
                self.assertEqual(budget_rules.cap_settings(SimpleNamespace(**options)), expected)

    def test_codex_does_not_inherit_a_claude_model(self):
        with patch.object(config, "TIER_SETTINGS", {"hard": {"cli": "codex"}}):
            self.assertEqual(runner.resolve("hard", fallback="opus"), runner.Route("codex", None))
            self.assertEqual(runner.resolve("hard", model="test-codex"), runner.Route("codex", "test-codex"))


class TestCodexText(unittest.TestCase):
    def setUp(self):
        credentials = patch.dict(os.environ, {"OPENAI_API_KEY": "fixture"})
        self.addCleanup(credentials.stop)
        credentials.start()
        cap = patch.object(config, "BUDGET_CAP", None)
        self.addCleanup(cap.stop)
        cap.start()
        self.route = runner.Route("codex", "test-codex")
        self.message = {
            "type": "message", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": "done"}],
        }

    def test_request_contains_no_tools_or_session(self):
        response = {"status": "completed", "output": [{"type": "reasoning"}, self.message]}
        with patch.object(codex, "build_opener") as opener:
            opener.return_value.open.return_value = io.BytesIO(json.dumps(response).encode())
            result = runner.helper("prompt", self.route, None, 45)
        request = opener.return_value.open.call_args.args[0]
        self.assertEqual(opener.return_value.open.call_args.kwargs["timeout"], 45)
        self.assertEqual(request.full_url, codex.RESPONSES_URL)
        self.assertEqual(json.loads(request.data), {
            "model": "test-codex", "input": "prompt", "tools": [], "tool_choice": "none", "store": False,
        })
        self.assertEqual((result.text, result.cost, result.session, result.failure), ("done", None, None, None))

    def test_refuses_tool_calls_even_after_text(self):
        for kind in ("function_call", "custom_tool_call", "mcp_call", "apply_patch_call", "unknown"):
            response = {"status": "completed", "output": [self.message, {"type": kind}]}
            with self.subTest(kind=kind), patch.object(codex, "build_opener") as opener:
                opener.return_value.open.return_value = io.BytesIO(json.dumps(response).encode())
                result = runner.helper("prompt", self.route, None, 45)
                self.assertIn("tool call or unknown output", result.failure)
                self.assertFalse(result.text)
                opener.return_value.open.assert_called_once()

    def test_auth_failure_does_not_surface_response_body(self):
        with patch.object(codex, "build_opener") as opener:
            opener.return_value.open.side_effect = HTTPError(codex.RESPONSES_URL, 401, "fixture", {},
                                                             io.BytesIO(b"private server error"))
            result = runner.helper("prompt", self.route, None, 45)
        self.assertTrue(result.failure.endswith("HTTP 401"))

    def test_missing_api_key_stops_before_network(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY": ""}), patch.object(codex, "build_opener") as opener:
            result = runner.helper("prompt", self.route, None, 45)
        self.assertIn("OPENAI_API_KEY", result.failure)
        opener.assert_not_called()
