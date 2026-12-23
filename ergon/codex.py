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


# A Codex model name is gpt-<version>-<family>, such as gpt-6.2-sol. A bare word names a family.
MODEL_NAME = re.compile(r"gpt-([0-9]{1,9}(?:\.[0-9]{1,9})*)-([a-z]+)")


def family_version(slug, family):
    """The version of `slug` as numbers when it belongs to `family`, else None."""
    found = MODEL_NAME.fullmatch(slug)
    return tuple(map(int, found[1].split("."))) if found and found[2] == family else None


def newest(slugs, family):
    """The highest version of `family` among `slugs`, or None."""
    found = [(version, slug) for slug in slugs if (version := family_version(slug, family))]
    return max(found)[1] if found else None


def proven(name):
    """The model a text-only call uses: an exact name as written, else the newest proven model of
    the family. A family with no proven model stays as written, and text() refuses it."""
    if not name or "-" in name:
        return name
    return newest(CATALOGS, name) or name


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


def _env():
    return {key: os.environ[key] for key in ("PATH", "HOME", "CODEX_HOME", "TMPDIR", "LANG") if key in os.environ}


def _version(binary, cwd, env):
    out = subprocess.run([binary, "--version"], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                         capture_output=True, text=True, timeout=5)
    return "" if out.returncode else out.stdout


def _login_problem(binary, cwd, env):
    if any(env.get(k) for k in ("OPENAI_API_KEY", "CODEX_API_KEY")):
        return "an API key in the environment replaces the ChatGPT sign-in"
    if not meets_minimum(_version(binary, cwd, env), VERSION):
        return f"the Codex CLI is older than {VERSION}"
    login = subprocess.run([binary, "login", "status"], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=5)
    if login.returncode or (login.stdout + login.stderr).strip() != "Logged in using ChatGPT":
        return "codex is not signed in with ChatGPT"
    return None


def login_problem(binary=None, env=None):
    """Why the Codex CLI on this machine cannot run a signed-in call, or None when it can (T-859)."""
    binary = binary or shutil.which("codex")
    if not binary:
        return "codex is not on PATH"
    try:
        with tempfile.TemporaryDirectory() as cwd:
            return _login_problem(binary, cwd, _env() if env is None else env)
    except (OSError, subprocess.SubprocessError):
        return "could not run the Codex CLI"


def text_problem(model, binary=None):
    """Why a text-only call cannot run `model` here, or None: the checks of text() before its launch.
    `model` is a family or an exact name, as proven() takes it (T-859)."""
    model = proven(model)
    if model not in CATALOGS:
        return f"the Codex model {model} has no zero-tool proof"
    if (platform.system(), platform.machine()) != ("Darwin", "arm64"):
        return "the zero-tool Codex CLI is verified only on macOS arm64"
    binary = binary or shutil.which("codex")
    minimum = CATALOGS[model][0]
    try:
        with tempfile.TemporaryDirectory() as cwd:
            if binary and meets_minimum(_version(binary, cwd, _env()), minimum):
                return None
    except (OSError, subprocess.SubprocessError):
        pass
    return f"the zero-tool settings for {model} require {minimum} or later"


def rate_limits(binary=None, env=None):
    """Read the signed-in account's current windows without a model turn."""
    from . import codex_worker

    binary = binary or shutil.which("codex")
    if env is None:
        env = _env()
    if not binary:
        return None
    try:
        with tempfile.TemporaryDirectory() as cwd:
            if _login_problem(binary, cwd, env):
                return None
            reply, = codex_worker._request(binary, cwd, env, (
                {"id": 2, "method": "account/rateLimits/read"},
            ))
            return reply.get("rateLimits") if isinstance(reply, dict) else None
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError, codex_worker.PolicyError):
        return None


def text(prompt, model, timeout):
    """Run a single text-only turn with the settings verified in T-750 and T-856.

    Only a model in CATALOGS launches, and it launches as `-m model` with only its own catalog.
    """
    from . import runner  # it imports this module

    if model not in CATALOGS:
        raise TextError(f"the zero-tool Codex CLI refuses the unproven model {model}; "
                        f"proven models: {', '.join(sorted(CATALOGS))}")
    minimum, digest, data = CATALOGS[model]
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
            if version.returncode or not meets_minimum(version.stdout, minimum):
                raise TextError(f"the zero-tool settings for {model} require {minimum} or later")
            catalog = Path(tmp, "models.json")
            catalog.write_bytes(data)
            if hashlib.sha256(catalog.read_bytes()).hexdigest() != digest:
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


# The models with a passing zero-tool verdict. Each maps to the oldest CLI it passed on, and to
# the SHA-256 and exact bytes of its own catalog. A catalog holds only the entry for its model.
# T-750 proved gpt-6.2-sol on 0.178.0. T-856 proved the others on 0.179.0, as
# tests/fixtures/codex/zero-tool-models.md records. Keep each catalog's bytes equal to the
# fixture named above it. To add a model, prove it the same way, then add its fixture and entry.
CATALOGS = {
    # zero-tool-catalog.json
    "gpt-6.2-sol": ("codex-cli 0.178.0", "7fe44713b6fa9bca2d24493559aedb71e17541268b8e4525342be0b3f31d5e7c", b'''{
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
'''),
    # zero-tool-catalog-gpt-6-luna.json
    "gpt-6-luna": ("codex-cli 0.179.0", "df23aee58e260eeeb3c44df50cb22b07766844735cb100d8344fd2706d41e7c9", b'''{
  "models": [
    {
      "slug": "gpt-6-luna",
      "display_name": "GPT-6-Luna",
      "description": "Fast and affordable model for easier tasks.",
      "default_reasoning_level": "medium",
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
        }
      ],
      "shell_type": "disabled",
      "visibility": "list",
      "supported_in_api": true,
      "priority": 9,
      "additional_speed_tiers": [
        "fast"
      ],
      "service_tiers": [
        {
          "id": "priority",
          "name": "Fast",
          "description": "1.5x speed"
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
      "context_window": 272000,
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
'''),
    # zero-tool-catalog-gpt-6.1-terra.json
    "gpt-6.1-terra": ("codex-cli 0.179.0", "0a5dc29472308857343f8e4656806d95400d5523bf5cdcad09327821718f1866", b'''{
  "models": [
    {
      "slug": "gpt-6.1-terra",
      "display_name": "GPT-6.1 Terra",
      "description": "Efficient model that excels at visual understanding and computer use.",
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
      "priority": 5,
      "additional_speed_tiers": [
        "fast"
      ],
      "service_tiers": [
        {
          "id": "priority",
          "name": "Fast",
          "description": "1.5x speed"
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
'''),
    # zero-tool-catalog-gpt-6.3-astra.json
    "gpt-6.3-astra": ("codex-cli 0.179.0", "f25c49c5b967cf64cc1c8e611e7f56f5147f0c20d2bbd9d2d180946fe0876eee", b'''{
  "models": [
    {
      "slug": "gpt-6.3-astra",
      "display_name": "GPT-6.3-Astra",
      "description": "Our most capable and intuitive model.",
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
        },
        {
          "effort": "persistent",
          "description": "Keep working on long-running tasks"
        }
      ],
      "shell_type": "disabled",
      "visibility": "list",
      "supported_in_api": true,
      "priority": 1,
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
      "context_window": 272000,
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
'''),
    # zero-tool-catalog-gpt-6.2-astra.json
    "gpt-6.2-astra": ("codex-cli 0.179.0", "51514ff94d7c23066fba850370d8e4cafed56b25c7b1895747c1cd34e5cea184", b'''{
  "models": [
    {
      "slug": "gpt-6.2-astra",
      "display_name": "GPT-6.2-Astra",
      "description": "Previous generation model for complex coding and professional work.",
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
      "context_window": 272000,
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
'''),
    # zero-tool-catalog-gpt-6.1-sol.json
    "gpt-6.1-sol": ("codex-cli 0.179.0", "4eb5d59eedf439a8675bff8df4b27e1bff4d648584ac5919d8340c05df972dc7", b'''{
  "models": [
    {
      "slug": "gpt-6.1-sol",
      "display_name": "GPT-6.1-Sol",
      "description": "Previous generation model for coding and everyday work.",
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
      "priority": 6,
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
'''),
    # zero-tool-catalog-gpt-6-astra.json
    "gpt-6-astra": ("codex-cli 0.179.0", "67ff0be71b9509898ac038f1c6d62a545f6215bb6359048fe6a4b54cd2521712", b'''{
  "models": [
    {
      "slug": "gpt-6-astra",
      "display_name": "GPT-6-Astra",
      "description": "Previous generation model for complex coding and professional work.",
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
      "priority": 7,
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
      "context_window": 272000,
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
'''),
    # zero-tool-catalog-gpt-6-sol.json
    "gpt-6-sol": ("codex-cli 0.179.0", "c4a0827649116e1723ebdf7728f110d91ea1a72d274f5660be540587eef6cde8", b'''{
  "models": [
    {
      "slug": "gpt-6-sol",
      "display_name": "GPT-6-Sol",
      "description": "Legacy model for coding and everyday work.",
      "default_reasoning_level": "medium",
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
      "priority": 8,
      "additional_speed_tiers": [
        "fast"
      ],
      "service_tiers": [
        {
          "id": "priority",
          "name": "Fast",
          "description": "1.5x speed"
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
      "context_window": 272000,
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
'''),
    # zero-tool-catalog-gpt-5.6-luna.json
    "gpt-5.6-luna": ("codex-cli 0.179.0", "9dede1b0233271a9b6b6ab34a7dceabdcd3460ed94851b520cb25c7dc68b3929", b'''{
  "models": [
    {
      "slug": "gpt-5.6-luna",
      "display_name": "GPT-5.6-Luna",
      "description": "Legacy fast model for simpler tasks.",
      "default_reasoning_level": "medium",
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
        }
      ],
      "shell_type": "disabled",
      "visibility": "list",
      "supported_in_api": true,
      "priority": 12,
      "additional_speed_tiers": [
        "fast"
      ],
      "service_tiers": [
        {
          "id": "priority",
          "name": "Fast",
          "description": "1.5x speed, increased usage"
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
      "context_window": 272000,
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
      "supports_reasoning_effort_updates": false,
      "node_repl_auto_review_required": true,
      "node_repl_disabled": false,
      "base_instructions": "You are a text-only assistant."
    }
  ]
}
'''),
}
