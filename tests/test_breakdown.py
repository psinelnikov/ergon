"""Tests for a standalone `ergon breakdown` on the chooser's pick (T-885); shared fixtures live in test_ergon.py.

Run: python3 tests/run_parallel.py test_breakdown
"""
import argparse
import contextlib
import io
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_ergon import BREAKDOWN_REPLY, DispatchProject, approve_epic  # noqa: E402


def run_on_pick(test, command, args, readings, reply):
    """Run `command(args)` in process with two providers listed (test_grade.two_providers) and
    runner.agent stood in for. Returns (output, routes): routes lists each agent call's
    (role, cli, model). Checks that the command asked the chooser once. A reading that an earlier
    dispatch recorded is not used: the chooser reads `readings` anew."""
    from ergon import budget as _budget
    from ergon import config as _config
    from ergon import runner
    from test_grade import two_providers
    _config.configure(test.root)
    _, choices, _ = two_providers(test, readings)
    test.enterContext(mock.patch.object(_budget, "READING_SECONDS", 0))
    routes = []

    def agent(role, prompt, cwd, timeout, log, *, budget, route=None, **kw):
        routes.append((role, route.cli, runner.agent_model(route, kw["agents"][kw["name"]])))
        return runner.Result(text=reply, cost=0.01)

    out = io.StringIO()
    with mock.patch.object(runner, "agent", side_effect=agent), contextlib.redirect_stdout(out):
        try:
            command(args)
        except SystemExit:
            pass
    test.assertEqual(choices.call_count, 1, routes)
    return out.getvalue(), routes


# Claude has used 80% of its week, Codex half of both windows: the chooser picks Codex. The other
# way round it picks Claude.
CODEX_ROOM = {"claude": (10, 80), "codex": (50, 50)}
CLAUDE_ROOM = {"claude": (10, 10), "codex": (50, 50)}


class TestStandaloneBreakdownChooser(DispatchProject):
    """T-885: with two providers listed, `ergon breakdown` runs as an agent call on the chooser's
    one pick, and its "asking" line names the model that runs."""

    def check(self, readings, want):
        from ergon import breakdown
        self.ergon("new", "epic", "Widgets", "--why", "Customers can't see their widgets",
                   "--when-done", "- GET /widgets lists them")
        approve_epic(self)
        args = argparse.Namespace(id="E-001", budget=None, timeout=1)
        out, routes = run_on_pick(self, breakdown.breakdown, args, readings, BREAKDOWN_REPLY)
        [(role, cli, model)] = routes
        self.assertEqual((role, cli), ("breakdown", want))
        self.assertIn(f"breakdown E-001: asking {model} (read-only", out)
        self.assertIn("breakdown E-001  done: 5 proposed", out)

    def test_breakdown_runs_on_codex_when_codex_has_more_room(self):
        self.check(CODEX_ROOM, "codex")

    def test_breakdown_runs_on_claude_when_claude_has_more_room(self):
        self.check(CLAUDE_ROOM, "claude")
