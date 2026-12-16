"""Headless command and result contracts."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ergon import config, runner, worker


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
