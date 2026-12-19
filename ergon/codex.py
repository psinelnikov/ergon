"""The signed-in Codex CLI transport for calls that require zero tools."""
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import tempfile
from pathlib import Path


# The oldest CLI that ergon accepts. Every later version is accepted too.
VERSION = "codex-cli 0.178.0"
MODEL = "gpt-6.2-sol"
CATALOG_HASH = "7fe44713b6fa9bca2d24493559aedb71e17541268b8e4525342be0b3f31d5e7c"
# Keep the exact bytes from tests/fixtures/codex/zero-tool-catalog.json in the installed module.
CATALOG = b'''{
  "models": [
    {
      "slug": "gpt-6.2-sol",
      "display_name": "GPT-6.2-Sol",
      "description": "Fast, go-to model for coding and everyday work.",
      "default_reasoning_level": "low",
      "supported_reasoning_levels": [
        {
          "effort": "low",
          "description": "Fast responses with lighter reasoning"
        },
        {
          "effort": "medium",
          "description": "Balances speed and reasoning depth for everyday tasks"
        },
        {
          "effort": "high",
          "description": "Greater reasoning depth for complex problems"
        },
        {
          "effort": "xhigh",
          "description": "Extra high reasoning depth for complex problems"
        },
        {
          "effort": "max",
          "description": "Maximum reasoning depth for the hardest problems"
        },
        {
          "effort": "ultra",
          "description": "Maximum reasoning with automatic task delegation"
        }
      ],
      "shell_type": "disabled",
      "visibility": "list",
      "supported_in_api": true,
      "priority": 2,
      "additional_speed_tiers": [
        "fast"
      ],
      "service_tiers": [
        {
          "id": "priority",
          "name": "Fast",
          "description": "2x speed, increased usage"
        }
      ],
      "availability_nux": null,
      "upgrade": null,
      "include_skills_usage_instructions": false,
      "include_plugin_usage_instructions": false,
      "include_apps_usage_instructions": false,
      "default_reasoning_summary": "none",
      "support_verbosity": true,
      "default_verbosity": "low",
      "truncation_policy": {
        "mode": "tokens",
        "limit": 10000
      },
      "supports_image_detail_original": true,
      "context_window": 500000,
      "max_context_window": 872000,
      "comp_hash": "3000",
      "effective_context_window_percent": 95,
      "experimental_supported_tools": [],
      "input_modalities": [
        "text"
      ],
      "supports_search_tool": false,
      "supports_experimental_context": false,
      "use_responses_lite": true,
      "supports_reasoning_effort_updates": true,
      "node_repl_auto_review_required": true,
      "node_repl_disabled": false,
      "base_instructions": "You are a text-only assistant."
    }
  ]
}
'''
DISABLED_FEATURES = (
    "shell_tool", "unified_exec", "hooks", "apps", "plugins", "remote_plugin",
    "multi_agent", "multi_agent_v2", "default_mode_request_user_input", "send_async_message",
    "tool_suggest", "image_generation", "view_image", "browser_use", "computer_use",
    "code_mode", "code_mode_host", "js_repl", "memories", "goals",
)


def _version_key(output):
    """The version as numbers. A prerelease sorts before its release."""
    found = re.search(r"(?<![\w.])([0-9]{1,9})\.([0-9]{1,9})\.([0-9]{1,9})(-[\w.-]+)?(?![\w.])", output)
    return (*map(int, found.group(1, 2, 3)), not found[4]) if found else None


def meets_minimum(output, minimum):
    """Whether `--version` output names the minimum version or a later one.

    Unreadable output is refused. There is no upper limit, so callers must keep their own launch checks.
    """
    installed = _version_key(output)
    return installed is not None and installed >= _version_key(minimum)


class TextError(Exception):
    """A text-only call could not return a verified reply."""

    def __init__(self, message, *, transport=False):
        super().__init__(message)
        self.transport = transport


def _reply(result):
    final, failure, terminal_failure = None, None, False
    last = None
    for line in result.stdout.splitlines():
        event = json.loads(line)
        last = event["type"]
        if last in ("item.started", "item.updated", "item.completed"):
            item = event["item"]
            if item["type"] not in ("reasoning", "agent_message"):
                raise TextError("the Codex CLI reported a tool call or unknown output")
            if last == "item.completed" and item["type"] == "agent_message":
                if item.get("phase") in (None, "final_answer"):
                    final = item["text"]
        elif last in ("error", "turn.failed"):
            if not terminal_failure:
                failure = event["error"]["message"] if last == "turn.failed" else event["message"]
                terminal_failure = last == "turn.failed"
        elif last not in ("thread.started", "turn.started", "turn.completed"):
            raise TextError("the Codex CLI reported an unknown event")
    if result.returncode or terminal_failure or last != "turn.completed":
        detail = failure or result.stderr.strip() or "the Codex CLI did not complete the turn"
        raise TextError(detail[:500], transport=True)
    if not isinstance(final, str) or not final.strip():
        raise TextError("the Codex CLI did not return a final answer")
    return final


def rate_limits(binary=None, env=None):
    """Read the signed-in account's current windows without a model turn."""
    from . import codex_worker

    binary = binary or shutil.which("codex")
    if env is None:
        env = {key: os.environ[key] for key in ("PATH", "HOME", "CODEX_HOME", "TMPDIR", "LANG")
               if key in os.environ}
    if not binary or any(env.get(k) for k in ("OPENAI_API_KEY", "CODEX_API_KEY")):
        return None
    try:
        with tempfile.TemporaryDirectory() as cwd:
            opts = dict(cwd=cwd, env=env, capture_output=True, text=True, timeout=5)
            version = subprocess.run([binary, "--version"], **opts)
            if version.returncode or not meets_minimum(version.stdout, VERSION):
                return None
            login = subprocess.run([binary, "login", "status"], **opts)
            if login.returncode or (login.stdout + login.stderr).strip() != "Logged in using ChatGPT":
                return None
            reply, = codex_worker._request(binary, cwd, env, (
                {"id": 2, "method": "account/rateLimits/read"},
            ))
            return reply.get("rateLimits") if isinstance(reply, dict) else None
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError, codex_worker.PolicyError):
        return None


def text(prompt, model, timeout):
    """Run a single text-only turn with the settings verified in T-750."""
    from . import runner  # it imports this module

    if model != MODEL:
        raise TextError(f"the zero-tool Codex CLI requires the explicit model {MODEL}")
    if (platform.system(), platform.machine()) != ("Darwin", "arm64"):
        raise TextError("the zero-tool Codex CLI is verified only on macOS arm64")
    binary = shutil.which("codex")
    if not binary:
        raise TextError("codex is not on PATH")
    binary = str(Path(binary).resolve())
    env = {key: os.environ[key] for key in ("PATH", "HOME", "CODEX_HOME", "TMPDIR", "LANG")
           if key in os.environ}
    try:
        with tempfile.TemporaryDirectory(prefix="ergon-codex-text-") as tmp:
            work = Path(tmp, "work")
            work.mkdir()
            options = dict(cwd=work, env=env, capture_output=True, encoding="utf-8")
            version = subprocess.run([binary, "--version"], stdin=subprocess.DEVNULL, timeout=5, **options)
            if version.returncode or not meets_minimum(version.stdout, VERSION):
                raise TextError(f"the zero-tool settings require {VERSION} or later")
            catalog = Path(tmp, "models.json")
            catalog.write_bytes(CATALOG)
            if hashlib.sha256(catalog.read_bytes()).hexdigest() != CATALOG_HASH:
                raise TextError("the zero-tool model catalog failed verification")
            login = subprocess.run([binary, "login", "status"], stdin=subprocess.DEVNULL, timeout=5, **options)
            if login.returncode or (login.stdout + login.stderr).strip() != "Logged in using ChatGPT":
                raise TextError("sign in to Codex with ChatGPT for zero-tool calls")
            cmd = [binary, "exec", "--json", "--ephemeral", "--ignore-user-config", "--ignore-rules",
                   "--skip-git-repo-check", "-s", "read-only", "-C", str(work), "-m", model,
                   "-c", 'approval_policy="never"', "-c", 'web_search="disabled"', "-c", "mcp_servers={}",
                   "-c", "tools.experimental_request_user_input={enabled=false}",
                   "-c", f"model_catalog_json={json.dumps(str(catalog))}"]
            for feature in DISABLED_FEATURES:
                cmd.extend(("--disable", feature))
            return _reply(runner.run_helper(cmd + ["--", "-"], input=prompt, timeout=timeout, cwd=work, env=env))
    except subprocess.TimeoutExpired:
        raise TextError("the Codex CLI call timed out") from None
    except (OSError, ValueError, TypeError, KeyError):
        raise TextError("could not verify the Codex CLI launch or reply") from None
