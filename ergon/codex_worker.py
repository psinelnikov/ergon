"""Prepare the isolated Codex configuration for a dispatched worker."""
import hashlib
import json
import math
import os
import platform
import select
import shlex
import shutil
import subprocess
import sys
import time
import uuid
import tomllib
from pathlib import Path

from . import codex as _codex
from . import config as _config
from . import gates as _gates


VERSION = _codex.VERSION
PROFILE = "ergon-worker"
FEATURES = {
    "hooks": True, "network_proxy": True, "unified_exec": True, "unified_exec_tty": False,
    "shell_snapshot": False, "plugins": False, "apps": False, "browser_use": False,
    "browser_use_external": False, "in_app_browser": False, "computer_use": False,
    "image_generation": False, "multi_agent_v2": False, "goals": False,
    "unbounded_connection_retries": False, "remote_plugin": False, "remote_control": False,
    "tool_suggest": False,
}


class PolicyError(Exception):
    """A required Codex launch protection could not be verified."""


def _quote(value):
    return json.dumps(str(value), ensure_ascii=False)


def host_codex_home():
    """The signed-in Codex home, before prepare() points the CLI at an isolated one."""
    configured = os.environ.get("CODEX_HOME")
    return (Path(configured).expanduser() if configured else Path.home() / ".codex").resolve()


def host_auth_file():
    """The credential target after any sign-in file links."""
    return (host_codex_home() / "auth.json").resolve()


def _active_developer_dir():
    """Find the macOS developer directory that xcrun uses in the worker shell."""
    if platform.system() != "Darwin":
        return None
    # The worker shell does not inherit DEVELOPER_DIR. Use the system selection.
    env = {key: value for key, value in os.environ.items() if key != "DEVELOPER_DIR"}
    try:
        selected = subprocess.run(["/usr/bin/xcode-select", "--print-path"], env=env,
                                  capture_output=True, text=True, check=True, timeout=5)
        path = Path(selected.stdout.strip())
        if path.is_absolute() and path.is_dir():
            return path.resolve()
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def policy(home, cwd, sandbox, git_dirs, *, read_only=False):
    """Return settings and a hook declaration owned by the dispatcher."""
    cwd, home = Path(cwd).resolve(), Path(home).resolve()
    project, state = _config.HOME.resolve(), _config.STATE.resolve()
    auth_home = host_codex_home()
    auth_file = host_auth_file()
    if auth_home == project or auth_home.is_relative_to(project) or project.is_relative_to(auth_home):
        raise PolicyError("the signed-in Codex home must stay outside the project")
    if auth_file == project or auth_file.is_relative_to(project) or project.is_relative_to(auth_file):
        raise PolicyError("the Codex auth file must stay outside the project")
    package = _config.PKG.resolve()
    command = shlex.join([sys.executable, "-I", str(package), "hook", "guard", "--harness", "codex",
                          "--worker", "--project", str(project)])
    if read_only:
        command += " --read-only"
    hook = {"type": "command", "command": command, "timeout": 10, "onFailure": "block"}
    hooks = {"hooks": {"PreToolUse": [{"matcher": ".*", "hooks": [hook]}]}}
    fs = sandbox["filesystem"]
    permissions = ({":minimal": "read", str(cwd): "read"} if read_only else
                   {str(Path(p).expanduser().resolve()): "write" for p in fs["allowWrite"]})
    shell_path = os.environ.get("PATH", os.defpath)
    if read_only:
        developer = _active_developer_dir()
        if developer is not None:
            permissions[str(developer)] = "read"
            # Run Git directly. The /usr/bin shim tries to write an xcrun cache.
            shell_path = os.pathsep.join((str(developer / "usr/bin"), shell_path))
    permissions.update({str(project): "read", str(state): "read", str(home): "deny", str(package): "read"})
    for path in fs["denyWrite"]:
        permissions[str(Path(path).parent.resolve())] = "read"
    for common_dir, git_dir in git_dirs:
        common, linked = Path(common_dir).resolve(), Path(git_dir).resolve()
        if read_only:
            permissions[str(common)] = "read"
            continue
        if common == linked or not linked.is_relative_to(common / "worktrees"):
            raise PolicyError("Codex workers require a linked Git worktree")
        permissions[str(common)] = "read"
        for name in ("objects", "refs/heads", "logs/refs/heads"):
            permissions[str(common / name)] = "write"
        permissions[str(linked)] = "write"
        permissions.update({str(linked / name): "read" for name in ("config", "config.worktree", "hooks")})
    permissions.update({str(Path(p).expanduser().resolve()): "read" for p in fs["denyWrite"]})
    permissions.update({str(Path(p).expanduser().resolve()): "deny" for p in fs["denyRead"]})
    permissions[str(auth_home)] = "deny"
    permissions[str(auth_file)] = "deny"
    config = [
        'approval_policy = "never"', f'default_permissions = "{PROFILE}"', 'web_search = "disabled"',
        'allow_login_shell = false', 'check_for_update_on_startup = false',
        *([f"model_auto_compact_token_limit = {_config.CODEX_COMPACT_TOKENS}"] if _config.CODEX_COMPACT_TOKENS else []),
        "[features]",
        *(f"{key} = {str(value).lower()}" for key, value in FEATURES.items()),
        "[agents]", "enabled = false",
        "[shell_environment_policy]", 'inherit = "none"',
        "[shell_environment_policy.set]", 'AI_AGENT = "1"',
        f'PATH = {_quote(shell_path)}',
        f'HOME = {_quote(Path.home())}',
        # Git cannot read the host's global config or update the index here.
        *([f'GIT_CONFIG_GLOBAL = {_quote(os.devnull)}', 'GIT_OPTIONAL_LOCKS = "0"'] if read_only else []),
        f'[projects.{_quote(project)}]', 'trust_level = "untrusted"',
    ]
    if cwd != project:
        config.extend([f'[projects.{_quote(cwd)}]', 'trust_level = "untrusted"'])
    config.append(f"[permissions.{PROFILE}]")
    if not read_only:
        config.append('extends = ":workspace"')
    config.extend([
        f"[permissions.{PROFILE}.filesystem]",
        *(f'{_quote(path)} = "{access}"' for path, access in permissions.items()),
    ])
    if read_only:
        config.extend([f"[permissions.{PROFILE}.network]", "enabled = false"])
        return "\n".join(config) + "\n", hooks
    config.extend([
        f"[permissions.{PROFILE}.network]", "enabled = true", "allow_local_binding = true",
        "allow_upstream_proxy = false",
        f"[permissions.{PROFILE}.network.domains]",
        *(f'{_quote(domain)} = "allow"' for domain in (*sandbox["network"]["allowedDomains"], "127.0.0.1", "localhost")),
    ])
    return "\n".join(config) + "\n", hooks


def _request(binary, cwd, env, requests, args=()):
    """Read app-server data without starting a model turn."""
    requests = (
        {"id": 1, "method": "initialize", "params": {
            "clientInfo": {"name": "ergon", "version": "1"}, "capabilities": {"experimentalApi": True},
        }},
        *requests,
    )
    results = []
    with subprocess.Popen([binary, *args, "app-server"], cwd=cwd, env=env, bufsize=0,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as server:
        buffer = b""
        try:
            for request in requests:
                server.stdin.write((json.dumps(request) + "\n").encode())
                deadline = time.monotonic() + 8
                while True:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise PolicyError("Codex hook discovery timed out")
                    if b"\n" in buffer:
                        line, _, buffer = buffer.partition(b"\n")
                        reply = json.loads(line)
                        if isinstance(reply, dict) and reply.get("id") == request["id"]:
                            break
                        continue
                    if not select.select([server.stdout], [], [], left)[0]:
                        raise PolicyError("Codex hook discovery timed out")
                    chunk = os.read(server.stdout.fileno(), 65536)
                    if not chunk or len(buffer) + len(chunk) > 1_000_000:
                        raise PolicyError("Codex hook discovery did not return a usable reply")
                    buffer += chunk
                if "result" not in reply:
                    raise PolicyError("Codex hook discovery did not return a usable reply")
                results.append(reply["result"])
        finally:
            server.kill()
    return results[1:]


def _inspect(binary, cwd, env, args=()):
    config, listing = _request(binary, cwd, env, (
        {"id": 2, "method": "config/read", "params": {"cwd": str(cwd)}},
        {"id": 3, "method": "hooks/list", "params": {"cwds": [str(cwd)]}},
    ), args)
    return config["config"], listing


def check_effort(binary, cwd, env, model, effort, effort_args):
    """Confirm the launch overrides in the same isolated Codex configuration."""
    try:
        active, _ = _inspect(binary, cwd, env, ["-c", f"model={_quote(model)}", *effort_args])
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        raise PolicyError("Codex could not report the effective model and effort") from None
    if active.get("model") != model or active.get("model_reasoning_effort") != effort:
        raise PolicyError("Codex configuration overrides the selected model or model_reasoning_effort")


def _check_settings(active, config):
    expected = tomllib.loads(config)
    for key in ("approval_policy", "default_permissions", "allow_login_shell", "web_search", "projects"):
        if active.get(key) != expected[key]:
            raise PolicyError(f"Codex did not apply the worker setting {key}")
    if active.get("model_auto_compact_token_limit") != expected.get("model_auto_compact_token_limit"):
        raise PolicyError("Codex did not apply the worker setting model_auto_compact_token_limit")
    for key in ("sandbox_mode", "sandbox_workspace_write", "mcp_servers", "notify", "profile"):
        if active.get(key):
            raise PolicyError(f"unexpected Codex worker setting {key}")
    for feature, value in FEATURES.items():
        if active["features"].get(feature) != value:
            raise PolicyError(f"Codex did not apply the worker feature {feature}")
    if active["agents"].get("enabled") is not False:
        raise PolicyError("Codex did not disable worker subagent tools")
    env = {key: value for key, value in active["shell_environment_policy"].items() if value is not None}
    if env != expected["shell_environment_policy"]:
        raise PolicyError("Codex did not apply the worker shell environment and agent marker")
    selected = {key: value for key, value in active["permissions"][PROFILE].items() if value is not None}
    for table in ("filesystem", "network"):
        selected[table] = {key: value for key, value in selected[table].items() if value is not None}
    if selected != expected["permissions"][PROFILE]:
        raise PolicyError("Codex did not apply the worker filesystem and network profile")


def _expected_hook(listing, home, expected):
    groups = listing.get("data")
    if not isinstance(groups, list) or len(groups) != 1 or not isinstance(groups[0], dict):
        raise PolicyError("could not verify the effective Codex guard")
    group = groups[0]
    hooks = group.get("hooks") or []
    if not isinstance(hooks, list) or len(hooks) != 1 or group.get("errors") or group.get("warnings"):
        raise PolicyError("Codex must load exactly one trusted worker guard")
    hook = hooks[0]
    key = f"{home / 'hooks.json'}:pre_tool_use:0:0"
    fields = {"key": key, "command": expected, "matcher": ".*", "async": False, "enabled": True,
              "eventName": "preToolUse", "handlerType": "command", "source": "user", "timeoutSec": 10}
    if (not isinstance(hook, dict) or any(hook.get(k) != value for k, value in fields.items())
            or not isinstance(hook.get("currentHash"), str) or not hook["currentHash"].startswith("sha256:")):
        raise PolicyError("the effective Codex hook differs from the Ergon worker guard")
    return hook


def _link_login(home):
    """Link the signed-in auth file without copying credential material into state."""
    source = host_codex_home() / "auth.json"
    if not source.is_file():
        raise PolicyError("Codex ChatGPT login missing: run `codex login`")
    try:
        links = source.stat().st_nlink
    except OSError:
        raise PolicyError("Codex ChatGPT login missing: run `codex login`") from None
    if links != 1:
        raise PolicyError("the Codex auth file must not be hard-linked")
    target = home / "auth.json"
    try:
        if target.is_symlink() and target.resolve() == source.resolve():
            return
        if target.exists() or target.is_symlink():
            target.unlink()
        target.symlink_to(source)
    except OSError:
        raise PolicyError("could not link the Codex ChatGPT login into the worker home") from None


def _check_login(binary, cwd, env):
    """Require the isolated home to report the same login kind as the zero-tool path."""
    try:
        login = subprocess.run([binary, "login", "status"], env=env, cwd=cwd, stdin=subprocess.DEVNULL,
                               capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        raise PolicyError("could not verify the Codex ChatGPT login") from None
    lines = (login.stdout + login.stderr).splitlines()
    if login.returncode or "Logged in using ChatGPT" not in (line.strip() for line in lines):
        raise PolicyError("Codex ChatGPT login missing: run `codex login`")


def prepare(home, cwd, sandbox, git_dirs, *, read_only=False):
    """Install and verify the policy before each fresh or resumed worker launch."""
    if (platform.system(), platform.machine()) != ("Darwin", "arm64"):
        raise PolicyError("the Codex worker sandbox is verified only on macOS arm64")
    binary = shutil.which("codex")
    if not binary:
        raise PolicyError("codex is not on PATH")
    binary = str(Path(binary).resolve())
    home, cwd = Path(home).resolve(), Path(cwd).resolve()
    if not home.is_relative_to(_config.RUNS.resolve()) or (not read_only and home.is_relative_to(cwd)):
        raise PolicyError("the Codex configuration must be in dispatcher state outside the worktree")
    env = {key: os.environ[key] for key in ("PATH", "HOME", "TMPDIR", "LANG")
           if key in os.environ}
    env.update(CODEX_HOME=str(home))
    env[_config.MAIN_CHECKOUT_ENV] = str(_config.HOME.resolve())
    env[_gates.WORKTREE_ENV] = str(cwd)
    try:
        version = subprocess.run([binary, "--version"], env=env, cwd=cwd, stdin=subprocess.DEVNULL,
                                 capture_output=True, check=True, text=True, timeout=5)
        if not _codex.meets_minimum(version.stdout, VERSION):
            raise PolicyError(f"the Codex worker policy requires {VERSION} or later")
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        config, hooks = policy(home, cwd, sandbox, git_dirs, read_only=read_only)
        # policy_hash reads this file, so a session resumes only on the version that wrote it.
        config = f"# {_quote(version.stdout.strip())}\n{config}"
        _link_login(home)
        _check_login(binary, cwd, env)
        config_path = home / "config.toml"
        config_path.write_text(config)
        (home / "hooks.json").write_text(json.dumps(hooks))
        expected = hooks["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        active, listing = _inspect(binary, cwd, env)
        _check_settings(active, config)
        hook = _expected_hook(listing, home, expected)
        config_path.write_text(config + f"\n[hooks.state.{_quote(hook['key'])}]\n"
                               f"trusted_hash = {_quote(hook['currentHash'])}\n")
        active, listing = _inspect(binary, cwd, env)
        _check_settings(active, config)
        verified = _expected_hook(listing, home, expected)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError):
        raise PolicyError("could not prepare the Codex worker policy") from None
    if verified.get("trustStatus") != "trusted" or verified["currentHash"] != hook["currentHash"]:
        raise PolicyError("Codex did not confirm trust in the Ergon worker guard")
    return binary, env


def policy_hash(home):
    """Identify the verified launch policy and CLI version that a saved thread used."""
    digest = hashlib.sha256()
    for name in ("config.toml", "hooks.json"):
        try:
            digest.update((home / name).read_bytes())
        except OSError:
            raise PolicyError(f"the verified Codex worker file {name} is unavailable") from None
    return digest.hexdigest()


def _turn_context(home, cwd, session):
    """Read the Codex rollout for this thread and worktree."""
    try:
        if str(uuid.UUID(session)) != session:
            return None
        paths = list((home / "sessions").glob(f"*/*/*/rollout-*-{session}.jsonl"))
        if len(paths) != 1 or not paths[0].resolve().is_relative_to(home / "sessions"):
            return None
        with paths[0].open("rb") as rollout:
            meta = json.loads(rollout.readline(1024 * 1024))
            if meta.get("type") != "session_meta" or meta["payload"]["id"] != session:
                return None
            context = None
            while line := rollout.readline(16 * 1024 * 1024):
                event = json.loads(line)
                if event.get("type") == "turn_context":
                    context = event["payload"]
        if not context or Path(context["cwd"]).resolve() != Path(cwd).resolve():
            return None
        if context.get("approval_policy") != "never" or not isinstance(context.get("model"), str):
            return None
        return {"model": context["model"], "effort": context.get("effort")}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return None


def last_request(home, session):
    """(when, tokens) of the last `token_count` event in a Codex rollout, or None when the rollout
    is unreadable or holds none. `when` is a Unix time and `tokens` is what that request sent."""
    from . import transcripts
    try:
        if str(uuid.UUID(session)) != session:
            return None
        paths = list((home / "sessions").glob(f"*/*/*/rollout-*-{session}.jsonl"))
        if len(paths) != 1:
            return None
        got = None
        with paths[0].open("rb") as rollout:
            while line := rollout.readline(16 * 1024 * 1024):
                if b'"token_count"' not in line:
                    continue
                event = json.loads(line)
                payload = event.get("payload") or {}
                if event.get("type") != "event_msg" or payload.get("type") != "token_count":
                    continue
                held = int(((payload.get("info") or {}).get("last_token_usage") or {}).get("input_tokens") or 0)
                at = transcripts._unix(event.get("timestamp"))
                if held and at is not None:
                    got = (at, held)
        return got
    except (OSError, ValueError, TypeError, AttributeError, RecursionError):
        return None


def run_usage(home, session, ended, seconds):
    """Describe the recorded turn of one worker run, including an incomplete turn."""
    from . import transcripts

    missing = ["Codex session file missing or unreadable"]
    try:
        if str(uuid.UUID(session)) != session:
            return missing
        paths = list((home / "sessions").glob(f"*/*/*/rollout-*-{session}.jsonl"))
        if len(paths) != 1 or not paths[0].resolve().is_relative_to(home / "sessions"):
            return missing
        end = transcripts._unix(ended)
        # History records end times to the second. A resume appends a new turn to the same file.
        start = end - seconds - 1 if end is not None and isinstance(seconds, (int, float)) else None
        turn = None
        with paths[0].open("rb") as rollout:
            meta = json.loads(rollout.readline())
            if meta.get("type") != "session_meta" or meta["payload"]["id"] != session:
                return missing
            for line in rollout:
                try:
                    event = json.loads(line)
                except (ValueError, RecursionError):
                    continue  # A stopped worker can leave a cut last line.
                if not isinstance(event, dict) or not isinstance(event.get("payload"), dict):
                    continue
                at = transcripts._unix(event.get("timestamp"))
                if end is not None and at is not None and at >= end + 1:
                    break
                payload = event["payload"]
                if event.get("type") == "event_msg" and payload.get("type") == "task_started":
                    turn = _RunUsage(at) if start is None or (at is not None and at >= start) else None
                if turn is not None:
                    try:
                        turn.read(event.get("type"), payload, at)
                    except (TypeError, AttributeError, ValueError, OverflowError):
                        continue
        return turn.describe() if turn is not None else ["Codex session file has no recorded turn for this run"]
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return missing


class _RunUsage:
    """Accumulate only recorded events from one turn. No inference from shell command text."""

    def __init__(self, start):
        self.start = self.last = start
        self.duration = None
        self.calls = 0
        self.files = set()
        self.commands = []
        self.failed = []
        self.tokens = {}
        self.turn_tokens = None
        self.context = None
        self.limits = None
        self.final = None
        self.reasoning = []

    def read(self, kind, p, at):
        if at is not None:
            self.last = at
        event = p.get("type")
        if kind == "response_item":
            if event in ("function_call", "custom_tool_call"):
                self.calls += 1
            elif event == "reasoning":
                self.reasoning.extend(x["text"] for x in p.get("summary", [])
                                      if isinstance(x, dict) and isinstance(x.get("text"), str) and x["text"])
            elif event == "message" and p.get("role") == "assistant" and p.get("phase") == "final_answer":
                self.final = "\n".join(x["text"] for x in p.get("content", [])
                                       if isinstance(x, dict) and isinstance(x.get("text"), str))
        elif kind == "token_usage_record" and isinstance(p.get("turn_token_usage"), dict):
            self.turn_tokens = p["turn_token_usage"]
        elif kind == "event_msg":
            if event == "item_completed" and isinstance(p.get("item"), dict):
                self.item(p["item"])
            elif event == "token_count":
                self.usage(p)
            elif event == "task_complete":
                self.duration = p.get("duration_ms")
                if isinstance(p.get("last_agent_message"), str):
                    self.final = p["last_agent_message"]

    def item(self, item):
        if item.get("type") == "CommandExecution":
            command = item.get("command")
            if isinstance(command, list) and all(isinstance(x, str) for x in command):
                command = shlex.join(command)
            if isinstance(command, str):
                self.commands.append(command)
                code = item.get("exit_code")
                if code not in (None, 0) or item.get("status") in ("failed", "declined"):
                    self.failed.append(f"{command} (exit {code})" if code is not None else command)
        elif item.get("type") == "FileChange" and item.get("status") == "completed":
            changes = item.get("changes")
            if isinstance(changes, dict):
                self.files.update(changes)
                self.files.update(c["move_path"] for c in changes.values()
                                  if isinstance(c, dict) and isinstance(c.get("move_path"), str))

    def usage(self, p):
        info = p.get("info") or {}
        last = info.get("last_token_usage") or {}
        # Older rollouts have request counts only. Sum those within this turn.
        for key, value in last.items():
            if type(value) is int:
                self.tokens[key] = self.tokens.get(key, 0) + value
        window, size = info.get("model_context_window"), last.get("input_tokens")
        if type(window) is int and window > 0 and type(size) is int:
            self.context = max(self.context or 0, 100 * size / window)
        rates = p.get("rate_limits") or {}
        for name in ("primary", "secondary"):
            used = (rates.get(name) or {}).get("used_percent")
            if type(used) in (int, float) and math.isfinite(used):
                self.limits = max(self.limits or 0, used)

    def describe(self):
        lines = []
        if type(self.duration) in (int, float):
            lines.append(f"turn {self.duration / 1000:.1f}s")
        elif self.start is not None and self.last is not None:
            lines.append(f"turn {self.last - self.start:.1f}s recorded (no completion recorded)")
        lines += [f"tool calls {self.calls}", f"files changed by recorded patches {len(self.files)}",
                  *sorted(self.files), f"commands failed {len(self.failed)}", *self.failed]
        tokens = self.turn_tokens or self.tokens
        labels = {"input_tokens": "in", "output_tokens": "out", "cached_input_tokens": "cache-read",
                  "reasoning_output_tokens": "thinking", "total_tokens": "total"}
        lines.append("tokens " + (", ".join(f"{label} {tokens[key]:,}" for key, label in labels.items()
                                             if type(tokens.get(key)) is int) or "not recorded"))
        lines.append("peak context window input " + (f"{self.context:.1f}%" if self.context is not None else "not recorded"))
        lines.append("highest usage limit " + (f"{self.limits:g}%" if self.limits is not None else "not recorded"))
        lines += ["last commands", *self.commands[-5:]] if self.commands else ["no commands recorded"]
        lines += ["final message", self.final] if self.final else ["no final message recorded"]
        lines += ["reasoning summaries", *self.reasoning] if self.reasoning else ["no reasoning text recorded"]
        return lines


class CapWatch:
    """Watch the usage windows of one worker call and say when the call must stop (T-766).

    runner.run_proc calls check() while the worker runs. Codex adds a `token_count` event to the
    rollout after each model turn. Invariants:
    - `shares` holds the points that the call's reservation holds in each window (budget.reserve).
    - One worker at a time runs in `home`. Each line added after __init__ belongs to this call.
    - The first event is the start of the call. The points of the first turn are not counted.
    - A reading that check() cannot use turns the watch off. It never stops the worker.
    - `warn` gets at most one line for each call.
    """

    def __init__(self, home, shares, warn):
        self.sessions, self.shares, self.warn = home / "sessions", shares, warn
        self.last, self.used = {}, dict.fromkeys(shares, 0.0)
        self.off, self.stop = False, None
        # A resumed session adds to its old rollout. Skip the events that are already there.
        self.read_to = {path: path.stat().st_size for path in self._rollouts()}

    def _rollouts(self):
        return sorted(self.sessions.glob("*/*/*/rollout-*.jsonl"))

    def _new_lines(self):
        for path in self._rollouts():
            with path.open("rb") as rollout:
                rollout.seek(self.read_to.get(path, 0))
                data = rollout.read()
            whole = data[:data.rfind(b"\n") + 1]  # Codex can be in the middle of the last line
            self.read_to[path] = self.read_to.get(path, 0) + len(whole)
            yield from whole.split(b"\n")

    def _turn_off(self, why):
        self.off = True
        self.warn(f"the mid-call stop is off for this call: {why}")

    def check(self):
        """Read the new events. Return True when the call has used its share of a window."""
        from . import runner as _runner
        if self.off or self.stop:
            return bool(self.stop)
        try:
            for line in self._new_lines():
                if b'"token_count"' not in line:
                    continue
                event = json.loads(line)
                payload = event.get("payload")
                if (event.get("type") != "event_msg" or not isinstance(payload, dict)
                        or payload.get("type") != "token_count"):
                    continue
                windows = _runner.codex_windows(payload.get("rate_limits"))
                if not windows or any(type(v) not in (int, float) or not math.isfinite(v)
                                      for w in windows.values() for v in w.values()):
                    self._turn_off("a Codex turn reported no usable rate_limits")
                    return False
                if self._count(windows):
                    return True
        except (OSError, ValueError, AttributeError, RecursionError) as error:
            self._turn_off(f"the Codex session file is not readable ({error})")
        return False

    def _count(self, windows):
        from .budget import RESET_JITTER
        for name, now in windows.items():
            last = self.last.setdefault(name, now)
            # After a reset, the window starts again at 0.
            reset = abs(now["reset"] - last["reset"]) > RESET_JITTER
            if not reset and now["used"] < last["used"]:
                continue
            self.used[name] += now["used"] - (0 if reset else last["used"])
            self.last[name] = now
            if self.used[name] >= self.shares[name]:
                self.stop = {"window": name, "used": round(self.used[name], 8), "share": round(self.shares[name], 8)}
                return True
        return False

    def finish(self):
        """Read the last events of a call that ended. Warn if it had no `token_count` event."""
        self.check()
        if not self.last and not self.off:
            self._turn_off("its Codex session file has no token_count event")


def session_context(home, cwd, session):
    context = _turn_context(home, cwd, session)
    if context is None:
        return None
    try:
        saved = json.loads((home / f"{session}.json").read_text())
        if (saved.get("model") == context["model"] and saved.get("effort") == context["effort"]
                and isinstance(saved.get("policy_hash"), str) and "configured_model" in saved):
            return saved
    except (OSError, ValueError, AttributeError):
        pass
    return None


def save_session(home, cwd, session, configured_model, fingerprint, requested_effort=None):
    context = _turn_context(home, cwd, session)
    if context is None:
        return None
    context.update(configured_model=configured_model, policy_hash=fingerprint, requested_effort=requested_effort)
    (home / f"{session}.json").write_text(json.dumps(context))
    return context
