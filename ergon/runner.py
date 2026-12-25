"""Run headless calls. Callers own the prompts and interpret the final text."""
import fcntl
import hashlib
import json
import math
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Optional

from . import codex as _codex
from . import codex_worker as _codex_worker
from . import config as _config
from . import gates as _gates
from . import limits as _limits


# Each tier maps to a model family. The provider's own CLI names the newest model in it (T-858).
# Invariant: no model version is written in this file, so a provider release needs no code change.
FAMILIES = {"claude": {"easy": "haiku", "medium": "sonnet", "hard": "opus"},
            "codex": {"easy": "luna", "medium": "terra", "hard": "sol"}}


@dataclass(frozen=True)
class Route:
    cli: str
    model: Optional[str]
    effort: Optional[str] = None
    effort_source: Optional[str] = None


def resolve(tier, *, model=None, fallback=None):
    """The CLI and model setting of a tier. The first setting given wins: `model` (--model), the
    tier table's model, [models.<cli>], `fallback` (an agent file's model, Claude only), then the
    built-in family. The name stays a family or an exact model. pin() finds the exact model.
    The CLI is the tier table's `cli`, else the provider that lists `model` when two are listed,
    else the first listed provider, else claude. Raises NoProvider for a model no CLI lists."""
    tier = _config.difficulty(tier)
    settings = _config.TIER_SETTINGS.get(tier, {})
    cli = settings.get("cli")
    if cli is None:
        cli = model_provider(model) if model and len(_config.PROVIDERS) > 1 else \
            (_config.PROVIDERS or ["claude"])[0]
    return provider_route(cli, tier, model or settings.get("model"), fallback)


def provider_route(cli, tier, model=None, fallback=None):
    """The route of `tier` on `cli`: `model`, else [models.<cli>], else `fallback` for Claude, else the family."""
    for chosen in (model, _config.MODELS.get(cli, {}).get(tier), fallback if cli == "claude" else None):
        if chosen:
            return Route(cli, chosen)
    return Route(cli, FAMILIES[cli][tier])


class NoProvider(ValueError):
    """No listed provider can take a call. `reasons` maps each listed provider to why."""

    def __init__(self, message, reasons):
        super().__init__(message)
        self.reasons = dict(reasons)


def _reasons(reasons):
    return "; ".join(f"{cli}: {why}" for cli, why in reasons.items())


def model_provider(name):
    """The first listed provider whose CLI lists model `name` (T-859). Raises NoProvider."""
    reasons = {}
    for cli in _config.PROVIDERS:
        try:
            model_info(cli, name)
            if name in LOOKUPS[cli][1]:
                return cli
            reasons[cli] = f"{CLAUDE_LOOKUP if cli == 'claude' else CODEX_LOOKUP} lists no model {name}"
        except LookupFailed as error:
            reasons[cli] = str(error)
    raise NoProvider(f"--model {name}: no listed provider lists this model ({_reasons(reasons)})", reasons)


# ---------- the provider chooser (T-859) ----------
# Invariants:
# - choose() picks only with two or more providers listed, no `cli` pin and no explicit model.
#   Else the call keeps resolve()'s one route, with the errors of today.
# - it decides once per call. budget.reserve() stays the final check before launch.
# - each skipped provider has a reason, and NoProvider names one for each listed provider.
# - a call counts as running from its reservation on. Reserve each pick before the next choose(),
#   or two calls that start together can pick the same provider. A scheduler that picks ahead of
#   the reservation passes its picks as `pending` (T-860).
# - Claude has no sign-in check of its own: a signed-out Claude reports no usage window.
CALLS = ("worker", "reader", "text")  # the protections a call needs: see _protection_problem()


@dataclass(frozen=True)
class Choice:
    route: Optional[Route]  # None only when `undecided` names the routes
    busy: bool = False  # a running call holds the cap of the pick: reserve() waits for it
    skipped: dict = None  # {provider: why it can't take the call}
    rooms: dict = None  # {provider: budget.room()'s state} of each candidate (T-860)
    # With `recorded` only: the routes of all candidates, when one of two or more has no reading.
    undecided: tuple = ()


def _protection_problem(route, call, permission):
    """Why `route` cannot enforce the protections of a `call` kind, or None. Claude enforces all."""
    if route.cli != "codex":
        return None
    if call == "worker" and permission not in ("auto", "never"):
        return f"codex cannot honor --permission-mode {permission}"
    if call == "text":
        return _codex.text_problem(route.model)
    return None


def _effort_problem(route, effort):
    try:
        model, levels = model_info(route.cli, route.model)
    except LookupFailed as error:
        return str(error)
    if levels is None:
        return f"effort support is unknown for {model}"
    if effort not in levels:
        return f"{model} does not support effort {effort}. Supported values are {', '.join(levels)}"
    return None


def choose(tier, call, *, effort=None, permission=None, budget=None, held=None, model=None, fallback=None,
           pending=None, recorded=False):
    """The provider for one `call` of `tier`, as a Choice. `call` is worker, reader or text.
    `effort` and `permission` are a worker's. `held` maps a provider to the usage limit or outage
    that holds it. Picks the idle candidate with the most room, then fewer running calls, then
    the order of the list. Raises NoProvider when no listed provider is a candidate.
    `pending` maps a provider to the kinds of calls a scheduler picked for it and has not reserved
    yet. `recorded` uses each provider's last recorded reading and reads no new one (T-860).
    A provider with no recorded reading stays a candidate. With two or more candidates, the Choice
    then has no route: `undecided` names them all, because only a launch can pick."""
    from . import budget as caps
    from . import history as _history
    if call not in CALLS:
        raise ValueError(f"unknown call kind {call!r}")
    tier = _config.difficulty(tier)
    if model or len(_config.PROVIDERS) < 2 or _config.TIER_SETTINGS.get(tier, {}).get("cli"):
        return Choice(resolve(tier, model=model, fallback=fallback), skipped={})
    rows, now = _history.read(), time.time()
    picks, skipped, rooms = [], {}, {}
    for index, cli in enumerate(_config.PROVIDERS):
        route = provider_route(cli, tier, fallback=fallback)
        why = (held or {}).get(cli)
        if why is None and not shutil.which(cli):
            why = f"{cli} is not on PATH"
        if why is None and cli == "codex":
            why = _codex.login_problem()
        if why is None:
            why = _protection_problem(route, call, permission)
        if why is None and call == "worker" and effort is not None:
            why = _effort_problem(route, effort)
        if why is None:
            state = caps.room(cli, budget, rows, now, pending=(pending or {}).get(cli, ()), recorded=recorded)
            why = state.get("problem")
        if why is not None:
            skipped[cli] = why
            continue
        rooms[cli] = state
        # an unknown room sorts as 0: it decides nothing, as a lone pick or as `undecided`
        picks.append(((state["busy"], -(state["room"] or 0), state["running"], index), route, state["busy"]))
    if not picks:
        raise NoProvider(f"no listed provider can take this {call} call: {_reasons(skipped)}", skipped)
    if len(picks) > 1 and any(state["room"] is None for state in rooms.values()):
        return Choice(None, skipped=skipped, rooms=rooms, undecided=tuple(route for _, route, _ in picks))
    _, route, busy = min(picks, key=lambda pick: pick[0])
    return Choice(route, busy, skipped, rooms)


def helper_route(name, *, model=None, fallback=None):
    """The route of helper `name`: the CLI and model of its tier in config.HELPERS. An explicit
    `model` (--model) still wins. Pass model=None for "no model chosen": a default is never
    passed on as an explicit model. An agent file's model (`fallback`) counts only while the
    helper keeps its default tier, so a [helpers] line that moves it also moves its model."""
    tier = _config.HELPERS[name]
    keep = fallback if tier == _config.HELPER_TIERS[name] else None
    return resolve(tier, model=model, fallback=keep)


def helper_agent(name, *, budget=None, held=None, fallback=None):
    """The route of helper agent `name`, breakdown or diagnose, picked once at launch by choose()
    as a reader (T-860). `fallback` is its agent file's model, as helper_route() takes it. With no
    candidate it keeps helper_route()'s route, and that launch refuses with the reason of today."""
    tier = _config.HELPERS[name]
    keep = fallback if tier == _config.HELPER_TIERS[name] else None
    try:
        return choose(tier, "reader", budget=budget, held=held, fallback=keep).route
    except NoProvider:
        return helper_route(name, fallback=fallback)


def agent_model(route, definition):
    """The model that an agent call on `route` launches, as agent() picks it. On Claude the agent
    definition's model wins. On another CLI the route's own model runs (T-885)."""
    return (definition.get("model") or route.model) if route.cli == "claude" else route.model


def claude_agent_model(name, fallback=None):
    """The model of helper agent `name` in its Claude agent definition. That definition runs on
    Claude only, so it names Claude's model even when the tier resolves to Codex (T-860)."""
    route = helper_route(name, fallback=fallback)
    if route.cli == "claude":
        return route.model
    tier = _config.HELPERS[name]
    return provider_route("claude", tier, fallback=fallback if tier == _config.HELPER_TIERS[name] else None).model


# The helpers that read the project with read-only tools. Every other runner.helper() call is
# text-only (T-873). Invariant: a helper named here passes read_only_in, and no other helper does.
# breakdown and diagnose run as agents: helper_agent() picks theirs (T-860).
HELPER_READERS = ("fill", "diagram")


def helper_kind(name):
    """The call kind that choose() takes for helper `name`: reader or text."""
    return "reader" if name in HELPER_READERS else "text"


def helper_choice(name, *, model=None, budget=None, held=None):
    """The route of one call of helper `name`, picked once by choose() (T-873). Pass the route on
    to the call: a second lookup could pick another provider. An explicit `model` skips the chooser,
    as does a single listed provider. `held` maps a provider to why it can't take the call.
    Raises NoProvider when no listed provider can take it."""
    return choose(_config.HELPERS[name], helper_kind(name), budget=budget, held=held, model=model).route


# ---------- the model lookup (T-858) ----------
# Each CLI lists its models and their effort levels without a user message: Claude Code answers the
# initialize control request, and Codex prints `codex debug models`.
# Invariants:
# - a name with no "-" is a family or a Claude alias. Only a family needs the lookup to launch.
# - a lookup is kept for at most LOOKUP_SECONDS, so a standing dispatch sees a new release.
#   A failed lookup is never kept.
# - a Codex family takes the highest version among the entries with visibility "list". A failed
#   Codex lookup refuses the call. A failed Claude lookup launches the alias, and the CLI's report
#   names the model in the call's row.
LOOKUP_SECONDS = 3600
LOOKUPS = {}  # cli: (time.monotonic() of the lookup, {name: (exact model, effort levels or None)})
CLAUDE_LOOKUP = "the Claude Code initialize lookup"
CODEX_LOOKUP = "the `codex debug models` lookup"


class LookupFailed(ValueError):
    """A provider CLI could not list its models, or listed no model of a family."""


def is_family(name):
    return bool(name) and "-" not in name


def _claude_models():
    request = json.dumps({"type": "control_request", "request_id": "initialize",
                          "request": {"subtype": "initialize"}}) + "\n"
    cmd = ["claude", "-p", "--strict-mcp-config", "--tools", "", "--no-session-persistence",
           "--input-format", "stream-json", "--output-format", "stream-json", "--verbose"]
    try:
        with tempfile.TemporaryDirectory() as cwd:
            out = subprocess.run(cmd, cwd=cwd, input=request, capture_output=True, text=True,
                                 check=True, timeout=15).stdout
        for line in out.splitlines():
            reply = (_decode(line) or {}).get("response")
            if not isinstance(reply, dict) or reply.get("request_id") != "initialize" \
                    or reply.get("subtype") != "success":
                continue
            models = {}
            for entry in reply["response"]["models"]:
                name, exact, levels = entry["value"], entry["resolvedModel"], entry.get("supportedEffortLevels")
                if not (isinstance(name, str) and isinstance(exact, str) and exact
                        and (levels is None or all(isinstance(level, str) for level in levels))):
                    raise ValueError("invalid model entry")
                models[name] = (exact, tuple(levels) if levels else None)
                models.setdefault(exact, models[name])
            return models
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, AttributeError, KeyError):
        pass
    raise LookupFailed(f"{CLAUDE_LOOKUP} failed")


def _codex_models():
    binary = shutil.which("codex")
    keep = ("PATH", "HOME", "CODEX_HOME", "TMPDIR", "LANG")
    try:
        if not binary:
            raise OSError("codex is not on PATH")
        with tempfile.TemporaryDirectory() as cwd:
            out = subprocess.run([binary, "debug", "models"], cwd=cwd, stdin=subprocess.DEVNULL,
                                 env={key: os.environ[key] for key in keep if key in os.environ},
                                 capture_output=True, text=True, check=True, timeout=15).stdout
        models, listed = {}, []
        for entry in json.loads(out)["models"]:
            slug = entry["slug"]
            levels = tuple(level["effort"] for level in entry.get("supported_reasoning_levels") or ())
            if not isinstance(slug, str) or not slug or not all(isinstance(level, str) for level in levels):
                raise ValueError("invalid model entry")
            models[slug] = (slug, levels or None)
            if entry.get("visibility") == "list":
                listed.append(slug)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, AttributeError, KeyError):
        raise LookupFailed(f"{CODEX_LOOKUP} failed") from None
    for slug in listed:
        found = _codex.MODEL_NAME.fullmatch(slug)
        if found and found[2] not in models:
            models[found[2]] = models[_codex.newest(listed, found[2])]
    return models


def model_info(cli, name):
    """(exact model, its effort levels or None) of a family or a model name, from the CLI's lookup.
    A model name the CLI does not list stays as written, with unknown levels. Raises LookupFailed."""
    at, models = LOOKUPS.get(cli, (None, None))
    if at is None or time.monotonic() - at >= LOOKUP_SECONDS:
        models = (_claude_models if cli == "claude" else _codex_models)()
        LOOKUPS[cli] = (time.monotonic(), models)
    if name in models:
        return models[name]
    if is_family(name):
        raise LookupFailed(f"{CLAUDE_LOOKUP if cli == 'claude' else CODEX_LOOKUP} lists no {name} model")
    return name, None


def pin(cli, name):
    """The exact model a launch and its rows name. An exact name needs no lookup. A Claude alias
    stays as written when its lookup fails. Raises LookupFailed for a Codex family."""
    if not is_family(name) or cli not in FAMILIES:
        return name
    try:
        return model_info(cli, name)[0]
    except LookupFailed:
        if cli == "codex":
            raise
        return name


def pinned(route):
    """The route with its exact model, or as it is when the lookup fails. Its launch refuses then."""
    try:
        return replace(route, model=pin(route.cli, route.model))
    except LookupFailed:
        return route


def available():
    return bool(shutil.which("claude"))


def route_fields(route):
    """A history row's CLI and exact model."""
    route = pinned(route)
    return {"cli": route.cli, **({"model": route.model} if route.model else {})}


def worker_effort(route, task, tier):
    """Choose the worker level and the exact model once. Reviews and helpers only resolve CLI and model."""
    tier = _config.difficulty(tier)
    route = pinned(route)
    if task.get("effort"):
        return replace(route, effort=task["effort"], effort_source=f"{task['id']} effort")
    value = _config.TIER_SETTINGS.get(tier, {}).get("effort")
    return replace(route, effort=value, effort_source=f"[tiers.{tier}].effort") if value is not None else route


def effort_fields(route):
    return {"requested_effort": route.effort} if route.effort is not None else {}


# The oldest CLI that ergon accepts for explicit effort. The settings probe checks every launch.
CLAUDE_EFFORT_VERSION = "2.1.352 (Claude Code)"


def effort_levels(route):
    """The levels the CLI lists for the route's model, or None when they are unknown (T-764)."""
    try:
        return model_info(route.cli, route.model)[1] if route.cli in FAMILIES and route.model else None
    except LookupFailed:
        return None


class EffortError(ValueError):
    pass


def _effort_error(route, why):
    return EffortError(f"{route.effort_source} requests {route.effort!r} for CLI {route.cli}, "
                       f"model {route.model or '(provider default)'}: {why}")


def _check_level(route, levels):
    if levels is None:
        raise _effort_error(route, "effort support is unknown for this model")
    values = ", ".join(levels)
    if route.effort not in levels:
        raise _effort_error(route, f"supported values are {values}")
    return values


def _listed_levels(route):
    """(exact model, levels) from the CLI's lookup. A failed lookup refuses the effort."""
    try:
        model, levels = model_info(route.cli, route.model)
    except LookupFailed as error:
        raise _effort_error(route, str(error)) from None
    return model, _check_level(route, levels)


def _claude_effort_args(route, cwd, command, resume):
    model, values = _listed_levels(route)
    try:
        version = subprocess.run(["claude", "--version"], cwd=cwd, capture_output=True,
                                 text=True, check=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        raise _effort_error(route, "cannot verify the Claude Code version") from None
    if not _codex.meets_minimum(version, CLAUDE_EFFORT_VERSION):
        raise _effort_error(route, f"effort requires {CLAUDE_EFFORT_VERSION} or later, not {version!r}")
    override = os.environ.get("CLAUDE_CODE_EFFORT_LEVEL")
    if override is not None and override != route.effort:
        raise _effort_error(route, f"CLAUDE_CODE_EFFORT_LEVEL overrides the selection. Supported values are {values}")

    # Launch the exact model the lookup lists. Query settings without a user message or tools.
    flags = ["--model", model, "--effort", route.effort]
    probe = [*command, *flags, "--strict-mcp-config", "--tools", "", "--no-session-persistence",
             "--input-format", "stream-json", "--output-format", "stream-json", "--verbose"]
    if resume:
        probe += ["--resume", resume]
    requests = "".join(json.dumps({"type": "control_request", "request_id": name,
                                   "request": {"subtype": name}}) + "\n"
                       for name in ("initialize", "get_settings"))
    try:
        out = subprocess.run(probe, cwd=cwd, input=requests, capture_output=True,
                             text=True, check=True, timeout=15).stdout
        replies = [json.loads(line).get("response", {}) for line in out.splitlines()]
        settings = next(reply["response"] for reply in replies
                        if reply.get("request_id") == "get_settings" and reply.get("subtype") == "success")
        applied = settings["applied"]
        effective = settings.get("effective") or {}
        env = effective.get("env") or {}
        if not isinstance(applied, dict) or not isinstance(env, dict):
            raise ValueError("invalid settings response")
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, AttributeError, KeyError, StopIteration):
        raise _effort_error(route, f"Claude Code could not verify applied settings. Supported values are {values}") from None
    if settings.get("served_settings_state") not in ("ineligible", "loaded"):
        raise _effort_error(route, f"Claude Code could not verify managed settings. Supported values are {values}")
    if any(source.get("CLAUDE_CODE_DISABLE_THINKING") == "1" or source.get("MAX_THINKING_TOKENS") == "0"
           for source in (os.environ, env)) or effective.get("alwaysThinkingEnabled") is False:
        raise _effort_error(route, f"Claude Code thinking is disabled. Supported values are {values}")
    if effective.get("fallbackModel"):
        raise _effort_error(route, f"cannot verify effort on a configured fallback model. Supported values are {values}")
    if (applied.get("apiProvider"), applied.get("model"), applied.get("effort")) != ("firstParty", model, route.effort):
        raise _effort_error(route, f"Claude Code applied different model or effort settings. Supported values are {values}")
    return flags


def _codex_effort_args(route):
    _listed_levels(route)
    return ["-c", f"model_reasoning_effort={json.dumps(route.effort)}"]


def resume_effort_problem(route, previous, context=None):
    """Keep legacy Claude resumes when neither launch selected effort."""
    requested = previous.get("requested_effort") if previous else None
    if requested != route.effort:
        return "the worker effort setting changed"
    if route.effort is not None:
        effective = context.get("effort") if context is not None else previous.get("effective_effort")
        if effective != route.effort:
            return "the worker's effective effort cannot be verified"
        if route.cli == "claude" and previous.get("model") != pinned(route).model:
            return "the Claude Code worker model setting changed"
    return None


def codex_home(cwd):
    key = hashlib.sha256(os.fsencode(Path(cwd).resolve())).hexdigest()
    return _config.RUNS / "codex-workers" / key


def codex_session(cwd, session):
    return _codex_worker.session_context(codex_home(cwd), cwd, session)


def codex_last_request(cwd, session):
    return _codex_worker.last_request(codex_home(cwd), session)


def codex_run_usage(cwd, run):
    """Read the turn of a journaled Codex worker. Failed runs may only name a thread in the log."""
    from . import history as _history
    session = run.get("session")
    if not session and run.get("log"):
        try:
            path = _history.log_path(run["log"]).resolve()
            if path.parent == _config.RUNS.resolve():
                with path.open() as log:
                    first = _decode(log.readline())
                if first and first.get("type") == "thread.started":
                    session = first.get("thread_id")
        except (OSError, ValueError, TypeError):
            pass
    return _codex_worker.run_usage(codex_home(cwd), session, run.get("at"), run.get("seconds"))


def codex_interruption(text, status=None, retry_after=None):
    """Classify terminal provider failures without using token counts."""
    code = re.search(r"\b(?:status|HTTP)[: ]+(\d{3})\b", text, re.I)
    if status is None and code:
        status = int(code[1])
    if status == 429 or re.search(r"usage[ _]limit|rate[ _]limit|too many requests", text, re.I):
        return {"limited": {"cli": "codex", "text": text[:200],
                              "resets_at": retry_after or _limits.reset_time(text)}}
    if (status is not None and 500 <= status <= 599) or (status is None and re.search(
            r"waiting for network|connection failed|error sending request|network is unreachable", text, re.I)):
        return {"offline": {"cli": "codex", "text": text[:200]}}
    return {}


KILLED = "ergon: killed"
KILLED_WHY = "killed by a second Ctrl-C"
PROCS, PROCS_LOCK, KILL_ALL = set(), threading.Lock(), threading.Event()


class Killed(Exception):
    """kill_workers() ended a helper's or a gate's process, or ran before it could start."""

    def __str__(self):
        return KILLED_WHY


def _start(cmd, **options):
    """Start `cmd` in a session of its own, or return None once KILL_ALL is set.
    Invariant: the check and the PROCS entry share one hold of PROCS_LOCK, as kill_workers() does.
    So each process is either killed by it or never started. The caller discards the entry."""
    with PROCS_LOCK:
        if KILL_ALL.is_set():
            return None
        p = subprocess.Popen(cmd, start_new_session=True, **options)
        PROCS.add(p)
    return p


def kill_workers():
    """Second Ctrl-C: kill every running worker and helper (and its process group) and refuse new ones."""
    KILL_ALL.set()
    with PROCS_LOCK:
        for p in list(PROCS):
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except OSError:
                pass


# ---------- the process groups run_proc started (T-651) ----------
# A worker runs in a session of its own (start_new_session), so a dispatch killed with kill -9 leaves
# it running, maybe still writing in its worktree. run_proc and run_gate write one record per process,
# <state>/runs/dispatch/procs/<pgid>.json with the group and its cwd, and remove it when the process
# ends; only a dispatch that died mid-run leaves one behind. recover_stranded (dispatch.py) asks
# live_procs(worktree) and leaves a task at `doing` while any group recorded in its worktree is alive.
# Invariants:
# - the record's `pgid` is the started process's pid, which start_new_session makes its group's id;
#   the group stays alive while any process in it is (the agent's own children included), and
#   os.killpg(pgid, 0) says so.
# - a record is written right after Popen returns: a dispatch killed between the two leaves none (that
#   window is not covered). A failure to write it only warns: it never stops a worker.
# - a record whose group is gone is deleted by the next live_procs; a reused pgid (after a reboot) can
#   only make recovery wait, never relaunch a task over a live worker.
def procs_dir():
    return _config.RUNS / "dispatch" / "procs"


def _record_proc(pid, cwd):
    if getattr(_config, "RUNS", None) is None:  # before configure(): the limits probe
        return None
    path = procs_dir() / f"{pid}.json"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"pgid": pid, "cwd": str(Path(cwd).resolve()), "dispatch": os.getpid(),
                                    "started": int(time.time())}) + "\n")
    except OSError as err:
        print(f"  warning: couldn't write {path} ({err})", flush=True)
        return None
    return path


def group_alive(pgid):
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # it exists, as another user's
        return True
    except OSError:
        return False
    return True


def live_procs(wt):
    """The process groups run_proc recorded with their cwd in worktree `wt` (or below it) that are
    still alive, oldest first; records of groups that are gone are deleted."""
    d = procs_dir()
    if not d.is_dir():
        return []
    root = Path(wt).resolve()
    live = []
    for path in sorted(d.glob("*.json")):
        try:
            rec = json.loads(path.read_text())
            pgid, cwd = rec["pgid"], Path(rec["cwd"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if not isinstance(pgid, int) or isinstance(pgid, bool) or pgid <= 1:
            continue
        if not group_alive(pgid):
            path.unlink(missing_ok=True)
        elif cwd == root or root in cwd.parents:
            live.append((rec.get("started") or 0, pgid))
    return [g for _, g in sorted(live)]


WATCH_SECONDS = 1  # how often run_proc asks its `watch` whether to stop the worker


def _communicate(p, timeout, watch):
    """p.communicate(timeout), but kill p's process group as soon as watch() is true."""
    if watch is None:
        return p.communicate(timeout=timeout)
    end = time.monotonic() + timeout
    while True:
        left = end - time.monotonic()
        try:
            return p.communicate(timeout=max(0, min(left, WATCH_SECONDS)))
        except subprocess.TimeoutExpired:
            if watch():
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except OSError:
                    pass
                return p.communicate()
            if left <= WATCH_SECONDS:
                raise


def run_proc(cmd, cwd, timeout, *, isolated_env=None, watch=None):
    """Run a worker in its own session (a terminal Ctrl-C doesn't reach it) so the dispatcher
    decides what an interrupt means. Returns (stdout, stderr); stderr starts with KILLED if
    kill_workers() ended it. A KeyboardInterrupt (Ctrl-C outside dispatch's own SIGINT handler:
    breakdown, finish --resolve) kills the worker's process group, so the call stops spending,
    and is raised again for the caller (cli.main turns it into one line).
    `watch` is called each WATCH_SECONDS while the worker runs. A true answer kills the process
    group; the caller knows that from its own watch.

    The agent's environment names this project's main checkout (config.MAIN_CHECKOUT_ENV, T-490):
    an agent shell's `ergon set`/`new` take config and state from there, not from its worktree's
    `.git` file, which it can rewrite."""
    home = getattr(_config, "HOME", None)  # None before configure(): the limits probe may run first
    env = isolated_env if isolated_env is not None else (
        {**os.environ, _config.MAIN_CHECKOUT_ENV: str(home)} if home else None)
    if env is not None:  # the worker guard's own worktree (gates.outside_worktree_reason, T-634)
        env[_gates.WORKTREE_ENV] = str(Path(cwd).resolve())
    options = {"stdin": subprocess.DEVNULL} if isolated_env is not None else {}
    p = _start(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, **options)
    if p is None:
        return "", KILLED
    rec = _record_proc(p.pid, cwd)  # T-651: outlives a dispatch killed while p runs
    try:
        out, err = _communicate(p, timeout, watch)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass
        out, err = p.communicate()
        err = f"timed out after {timeout // 60} min\n{err or ''}"
    except KeyboardInterrupt:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass
        p.wait()
        raise
    finally:
        with PROCS_LOCK:
            PROCS.discard(p)
        if rec is not None:
            rec.unlink(missing_ok=True)
    if KILL_ALL.is_set() and p.returncode == -signal.SIGKILL and not err.startswith("timed out"):
        return out or "", KILLED
    if isolated_env is not None and p.returncode and not (err or "").startswith("timed out"):
        err = f"Codex CLI exited with status {p.returncode}\n{err or ''}"
    return out or "", err or ""


def transcript_result(session, wt):
    """A stand-in for `claude -p`'s JSON result, read from the session's transcript under
    transcripts.root(): {"session_id", "result", "total_cost_usd", "transcript": <path>}, or None
    when there is no transcript or no assistant text in it. Invariants: result is the text of the
    last main-thread (not sidechain) assistant message, its text blocks joined in order (Claude
    Code may write one message's blocks as several rows sharing message.id); the cost is the
    transcript's cost-state account (transcripts.read), 0 without one. Tries wt as given and its
    realpath, as resume_choice does."""
    from . import transcripts
    for cwd in dict.fromkeys([str(wt), os.path.realpath(wt)]):
        path = os.path.join(transcripts.root(), transcripts.project_name(cwd), f"{session}.jsonl")
        try:
            fh = open(path, "rb")
        except OSError:
            continue
        last_id, parts = None, []
        with fh:
            for line in fh:
                if b'"assistant"' not in line:
                    continue
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(e, dict) or e.get("type") != "assistant" or e.get("isSidechain"):
                    continue
                msg = e.get("message") or {}
                texts = [b.get("text") or "" for b in msg.get("content") or []
                         if isinstance(b, dict) and b.get("type") == "text"]
                if not any(t.strip() for t in texts):
                    continue
                mid = msg.get("id") or id(e)
                if mid != last_id:
                    last_id, parts = mid, []
                parts += texts
        text = "\n".join(parts).strip()
        if not text:
            return None
        cost = (transcripts.read(path) or {}).get("cost") or 0
        return {"session_id": session, "result": text, "total_cost_usd": cost, "transcript": path}
    return None


def window(out):
    """The 5-hour window in `claude -p --output-format stream-json` output, as
    {"utilization": 0..1, "resets_at": epoch seconds, "cost": the call's USD}, or None. When the
    event also carries the weekly window, it comes as "seven_day": {"utilization", "resets_at"}
    along with the primary window."""
    win, cost = None, 0.0
    for line in (out or "").splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        if d.get("type") == "result":
            cost = float(d.get("total_cost_usd") or 0)
        if d.get("type") != "rate_limit_event" or win:
            continue
        info = d.get("rate_limit_info")
        if not isinstance(info, dict):
            continue
        unified = info.get("unifiedWindows")
        unified = unified if isinstance(unified, dict) else {}
        w = unified.get("five_hour")
        if not w and info.get("rateLimitType") == "five_hour" and "utilization" in info:
            w = {"utilization": info["utilization"], "resetsAt": info.get("resetsAt")}
        if isinstance(w, dict) and type(w.get("utilization")) in (int, float):
            win = {"utilization": float(w["utilization"]), "resets_at": w.get("resetsAt")}
            wk = unified.get("seven_day")
            if isinstance(wk, dict) and type(wk.get("utilization")) in (int, float):
                win["seven_day"] = {"utilization": float(wk["utilization"]), "resets_at": wk.get("resetsAt")}
    return dict(win, cost=cost) if win else None


def codex_windows(data):
    """Normalize Codex app-server windows or a recorded rollout snapshot."""
    if not isinstance(data, dict):
        return None
    if data.get("limitId", data.get("limit_id")) not in (None, "codex"):
        return None
    out = {}
    for key, name, minutes in (("primary", "5h", 300), ("secondary", "7d", 10080)):
        w = data.get(key)
        if not isinstance(w, dict) or w.get("windowDurationMins", w.get("window_minutes")) != minutes:
            return None
        out[name] = {"used": w.get("usedPercent", w.get("used_percent")),
                     "reset": w.get("resetsAt", w.get("resets_at"))}
    return out


def usage_windows(provider, timeout=None, **options):
    """Read both current windows in percentage points and epoch seconds, or return None."""
    if provider == "claude":
        if not available():
            return None
        data = _limits.probe(timeout=min(timeout, _limits.PROBE_TIMEOUT)) if timeout is not None else _limits.probe()
        if not data or not data.get("seven_day"):
            return None
        out = {name: {"used": 100 * w["utilization"], "reset": w.get("resets_at")}
               for name, w in (("5h", data), ("7d", data["seven_day"]))}
    elif provider == "codex":
        out = codex_windows(_codex.rate_limits(**options))
    else:
        return None
    if not out:
        return None
    for w in out.values():
        if any(type(w[k]) not in (int, float) or not math.isfinite(w[k]) for k in ("used", "reset")):
            return None
        if not 0 <= w["used"] <= 100 or w["reset"] <= time.time():
            return None
    return out


def result_line(out):
    """The last `result` message in stream-json output `out`, or None."""
    res = None
    for line in (out or "").splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if isinstance(d, dict) and d.get("type") == "result" and isinstance(d.get("result"), str):
            res = d
    return res


@dataclass
class Result:
    text: str = ""
    cost: Optional[float] = None
    session: Optional[str] = None
    failure: Optional[str] = None
    limited: Optional[dict] = None
    offline: Optional[dict] = None
    transcript: Optional[str] = None
    invalid: bool = False
    killed: bool = False
    metadata: Optional[dict] = None
    fresh_because: Optional[str] = None
    refusal: Optional[Exception] = None
    model: Optional[str] = None  # the model the CLI reports


def _decode(out):
    try:
        data = json.loads(out)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _result(data, role=None):
    text = str(data.get("result") or "")
    failure = None
    if data.get("is_error"):
        reason = data.get("subtype") or data.get("terminal_reason")
        failure = f"{role} errored ({reason}): {text[:200]}" if role else f"claude failed ({text[:300] or 'no output'})"
    return Result(text=text, cost=data.get("total_cost_usd"), session=data.get("session_id"), failure=failure,
                  limited=_limits.stop(data), offline=_limits.unreachable(data), model=_used_model(data))


def _used_model(data):
    """The model a `claude -p` JSON reply reports, or None. When subagents used other models
    too, the first one is the call's own: all its points go to that one."""
    used = (data or {}).get("modelUsage")
    return next(iter(used), None) if isinstance(used, dict) else None


def _agent_route_failure(route):
    if route.cli != "codex":
        return f"unsupported agent CLI {route.cli!r}"
    return 'cli = "codex" requires a verified read-only tool allowlist for project calls'


def _codex_worker_result(out, err, resume):
    if err.startswith(KILLED):
        return Result(failure=KILLED_WHY, killed=True)
    if err.startswith("timed out"):
        return Result(failure=err.splitlines()[0], invalid=True)
    # JSON strings may contain Unicode line separators; JSONL records end at LF.
    lines = out.split("\n")
    if lines[-1] == "":
        lines.pop()
    events = [_decode(line) for line in lines]
    if not events or any(event is None for event in events):
        interruption = codex_interruption(err)
        if interruption:
            return Result(failure=err.splitlines()[0], **interruption)
        return Result(failure="Codex worker output was not JSONL", invalid=True)
    if events[0].get("type") != "thread.started":
        return Result(failure="Codex worker did not report a thread", invalid=True)
    session = events[0].get("thread_id")
    try:
        if str(uuid.UUID(session)) != session or (resume and session != resume):
            raise ValueError
    except (ValueError, AttributeError, TypeError):
        return Result(failure="Codex worker reported an incompatible thread", invalid=True)
    final, failure, fatal = None, None, False
    for event in events:
        if event.get("type") in ("error", "turn.failed"):
            error = event.get("error")
            why = error.get("message") if isinstance(error, dict) else event.get("message")
            if not fatal:
                failure = str(why or "no error details")
                fatal = event["type"] == "turn.failed"
        item = event.get("item")
        if event.get("type") == "item.completed" and isinstance(item, dict) and (
                item.get("type"), item.get("phase")) == ("agent_message", "final_answer"):
            final = item.get("text")
    if (fatal or err.startswith("Codex CLI exited") or events[-1].get("type") != "turn.completed"
            or not isinstance(final, str) or not final.strip()):
        if failure:
            return Result(session=session, failure=f"Codex worker failed: {failure[:200]}",
                          **codex_interruption(failure))
        return Result(session=session, failure="Codex worker did not complete with a final answer", invalid=True)
    return Result(text=final, session=session)


def _cap_stopped(result, stop, cap, budget):
    """Make `result` a usage-limit stop (T-766). The share of the call in one window is used up."""
    from . import budget as caps
    from . import history as _history
    # Only ended calls count here: a call that another dispatch started since then holds points too.
    ended = [row for row in _history.read() if row.get("ended")]
    text = (f"Codex call stopped after {stop['used']:g} points of the {stop['window']} window; "
            f"its share was {stop['share']:g} of budget_cap {cap:g}%")
    return replace(result, failure=text, invalid=False, offline=None, limited={
        "cli": "codex", "text": text, "resets_at": caps.cap_state("codex", budget, ended)["frees"],
        "cap_stop": {**stop, "cap": cap}})


def _run_codex_worker(route, prompt, cwd, timeout, log, instructions, resume, fresh_prompt, on_launch, budget):
    from . import budget as caps
    from . import worker as _worker
    from . import gitops as _gitops

    cwd = Path(cwd).resolve()
    fallback = None
    try:
        route = replace(route, model=pin("codex", route.model))
        effort_args = _codex_effort_args(route) if route.effort is not None else []
        home = codex_home(cwd)
        if resume and str(uuid.UUID(resume)) != resume:
            raise _codex_worker.PolicyError("the Codex resume ID must be a thread UUID")
        git_dirs = []
        checkouts = [(cwd, _config.HOME)] + [(cwd / c["rel"], c["path"]) for c in _config.COMPANIONS
                                             if (cwd / c["rel"] / ".git").exists()]
        for checkout, origin in checkouts:
            common = _gitops.git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=checkout)
            trusted = _gitops.git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=origin)
            if Path(common).resolve() != Path(trusted).resolve():
                raise _codex_worker.PolicyError("the worktree does not belong to its configured repository")
            git_dirs.append((common, _gitops.git("rev-parse", "--absolute-git-dir", cwd=checkout)))
        binary, env = _codex_worker.prepare(home, cwd, _worker.worker_sandbox(), git_dirs)
        if effort_args:
            _codex_worker.check_effort(binary, cwd, env, route.model, route.effort, effort_args)
        cmd = [binary, "exec", "--json", "--strict-config", "--ignore-rules", "-C", str(cwd)]
        model = route.model
        policy_hash = _codex_worker.policy_hash(home)
        if resume:
            context = _codex_worker.session_context(home, cwd, resume)
            if (not context or context["policy_hash"] != policy_hash or context["configured_model"] != model
                    or context.get("requested_effort") != route.effort
                    or (effort_args and context.get("effort") != route.effort)):
                fallback = "the Codex session no longer matches the worker settings"
                if fresh_prompt is None:
                    raise _codex_worker.PolicyError(fallback)
                resume, prompt = None, fresh_prompt
            else:
                model = context["model"]
        if model:
            cmd.extend(["--model", model])
        cmd.extend(effort_args)
        if resume:
            cmd.extend(["resume", resume])
        text = ("Tracker state is read-only. Send FOUND and QUESTION lines to the dispatcher.\n\n"
                + instructions + "\n\n" + prompt)
        with caps.reserve("codex", budget, timeout, kind="worker", model=model, binary=binary, env=env) as call:
            held = caps.cap_state("codex", budget)  # "held" is what reserve() just took for this call
            watch = _codex_worker.CapWatch(
                home, {name: w["held"] for name, w in held["windows"].items()},
                lambda why: _worker.print(f"  warning: {cwd.name}  {why}", flush=True))
            if on_launch:
                on_launch(route.effort, fallback)
            out, err = run_proc([*cmd, "--", text], cwd, timeout, isolated_env=env, watch=watch.check)
            stop = watch.stop
            watch.finish()
            if not model:  # the launch named none: the thread's rollout reports the one Codex chose
                thread = (_decode(out.split("\n", 1)[0]) or {}).get("thread_id")
                call["model"] = (_codex_worker._turn_context(home, cwd, str(thread)) or {}).get("model")
    except (_codex_worker.PolicyError, _gitops.GitError, OSError, ValueError) as error:
        if route.effort is not None and not isinstance(error, (EffortError, LookupFailed)):
            values = ", ".join(effort_levels(route) or ())
            error = _effort_error(route, f"cannot verify the launch ({error}). Supported values are {values}")
        reason = f'cli = "codex" worker launch refused: {error}'
        log.write_text(json.dumps({"error": reason}))
        return Result(failure=reason, invalid=True)
    log.write_text(out)
    if err.strip():
        log.with_suffix(".err").write_text(err)
    if stop and not out.endswith("\n"):
        out = out[:out.rfind("\n") + 1]  # the kill can cut the last event
    result = _codex_worker_result(out, err, resume)
    if stop and result.failure and not result.killed:  # a call that finished first keeps its answer
        result = _cap_stopped(result, stop, held["cap"], budget)
    result.fresh_because = fallback
    if result.session:
        try:
            context = _codex_worker.save_session(home, cwd, result.session, route.model, policy_hash, route.effort)
        except OSError:
            context = None
        if context:
            result.metadata = {key: context[key] for key in ("model", "effort") if context.get(key)}
            if context.get("effort"):
                result.metadata["effective_effort"] = context["effort"]
        if effort_args and not (result.failure or result.limited or result.offline):
            if not context or context["effort"] != route.effort or context["model"] != route.model:
                result.failure = str(_effort_error(route, "the Codex turn did not confirm the selected model and effort"))
            else:
                result.metadata["effective_effort"] = route.effort
    return result


def _codex_reader(route, prompt, cwd, timeout, log=None, budget=None, read_repos=()):
    """Run a read-only Codex agent in cwd. read_repos: the companion repos of the task (the reviewer's).
    Invariant: the profile reads each one's Git directory, found from its configured checkout, never
    from a worktree the worker could rewrite. It grants nothing else on top of a read-only call."""
    from . import budget as caps
    from . import gitops as _gitops
    from . import worker as _worker

    cwd = Path(cwd).resolve()
    try:
        route = replace(route, model=pin("codex", route.model))
        # A task worktree's .git file is the worker's to rewrite: grant the main checkout's common
        # directory, and refuse a cwd whose .git names any other, as _run_codex_worker does.
        common = _gitops.git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=cwd)
        trusted = _gitops.git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=_config.HOME)
        if Path(common).resolve() != Path(trusted).resolve():
            raise _codex_worker.PolicyError("the worktree does not belong to its configured repository")
        commons = [trusted] + [_gitops.git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=x)
                               for x in read_repos]
        _config.RUNS.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="codex-reader-", dir=_config.RUNS) as home:
            binary, env = _codex_worker.prepare(home, cwd, _worker.worker_sandbox(),
                                                [(c, c) for c in dict.fromkeys(commons)], read_only=True)
            cmd = [binary, "exec", "--json", "--ephemeral", "--strict-config", "--ignore-rules", "-C", str(cwd)]
            if route.model:
                cmd.extend(["--model", route.model])
            with caps.reserve("codex", budget, timeout, kind="reader", model=route.model, binary=binary, env=env):
                out, err = run_proc([*cmd, "--", prompt], cwd, timeout, isolated_env=env)
    except (_codex_worker.PolicyError, _gitops.GitError, OSError, ValueError) as error:
        reason = f'cli = "codex" read-only helper launch refused: {error}'
        if log:
            log.write_text(json.dumps({"error": reason}))
        return Result(failure=reason, invalid=True)
    if log:
        log.write_text(out)
        if err.strip():
            log.with_suffix(".err").write_text(err)
    return _codex_worker_result(out, err, None)


def agent(role, prompt, cwd, timeout, log, *, budget, route=None, **kwargs):
    from . import budget as caps
    provider = route.cli if route else "claude"
    try:
        if provider == "codex":
            return _agent(role, prompt, cwd, timeout, log, budget=budget, route=route, **kwargs)
        # The agent definition names the model it launches with; a worker's --model is the same route.
        agents, name = kwargs.get("agents") or {}, kwargs.get("name")
        model = pin("claude", agents.get(name, {}).get("model") or (route and route.model))
        if model and agents.get(name, {}).get("model") not in (None, model):
            kwargs["agents"] = {**agents, name: {**agents[name], "model": model}}
        known = None if is_family(model) else model  # a failed lookup launches the alias
        with caps.reserve(provider, budget, timeout, kind=role, model=known) as call:
            result = _agent(role, prompt, cwd, timeout, log, budget=None, route=route, **kwargs)
            if not known:
                call["model"] = reported_model(log) or model
            return result
    except caps.Refused as err:
        log.write_text(json.dumps({"error": str(err)}))
        return _cap_failure(provider, err)


def reported_model(log):
    """The model that a `claude -p` JSON log reports, or None (_used_model)."""
    try:
        return _used_model(_decode(Path(log).read_text()))
    except OSError:
        return None


def _cap_failure(provider, err):
    if err.resets_at:
        return Result(failure=str(err), limited={"cli": provider, "text": str(err), "resets_at": err.resets_at},
                      refusal=err)
    return Result(failure=str(err), invalid=True, refusal=err)


# The roles that only read. On Codex they run in the read-only reader (_codex_reader), never as a worker.
READ_ONLY_ROLES = ("breakdown", "diagnose", "verifier", "reviewer")


def _agent(role, prompt, cwd, timeout, log, *, agents, name, permission, settings, budget,
          allow=None, deny=None, resume=None, route=None, fresh_prompt=None, on_launch=None, read_repos=()):
    """Run a named agent. Fresh and resumed workers have identical guard and sandbox settings.
    read_repos: on Codex, the repos whose Git directories a read-only role may also read
    (_codex_reader). Claude's read-only sandbox already reads them, so it ignores the list."""
    if route is not None and route.cli != "claude":
        if route.cli == "codex" and role in READ_ONLY_ROLES:
            instructions = agents.get(name, {}).get("prompt", "")
            return _codex_reader(route, instructions + "\n\n" + prompt, cwd, timeout, log, budget, read_repos)
        if route.cli == "codex" and role == "worker":
            if permission in ("auto", "never"):
                instructions = agents.get(name, {}).get("prompt", "")
                return _run_codex_worker(route, prompt, cwd, timeout, log, instructions, resume, fresh_prompt, on_launch, budget)
            refusal = f'cli = "codex" cannot honor --permission-mode {permission}'
        else:
            refusal = _agent_route_failure(route)
        log.write_text(json.dumps({"error": refusal}))
        return Result(failure=refusal, invalid=True)
    cmd = ["claude", "-p", "--agents", json.dumps(agents), "--agent", name, "--permission-mode", permission]
    if allow is not None:
        cmd += ["--allowedTools", ",".join(allow), "--disallowedTools", ",".join(deny)]
    cmd += ["--settings", settings]
    session = None
    effort_args = []
    fallback = None
    if role == "worker":
        if route is not None and route.effort is not None:
            try:
                try:
                    effort_args = _claude_effort_args(route, cwd, cmd, resume)
                except EffortError:
                    if not resume or fresh_prompt is None:
                        raise
                    effort_args = _claude_effort_args(route, cwd, cmd, None)
                    resume, prompt = None, fresh_prompt
                    fallback = "Claude Code could not verify the selected effort on the saved session"
            except EffortError as error:
                log.write_text(json.dumps({"error": str(error)}))
                return Result(failure=str(error), invalid=True)
            cmd += effort_args
        # Never load MCP servers from the user or project into a worker.
        cmd.append("--strict-mcp-config")
        session = resume or str(uuid.uuid4())
    cmd += ["--output-format", "json"]
    if session:
        cmd += ["--resume" if resume else "--session-id", session]
    try:
        if on_launch:
            on_launch(route.effort, fallback)
        out, err = run_proc(cmd + [prompt], cwd, timeout)
    except OSError as error:
        reason = f"could not launch claude: {error.strerror or error}"
        log.write_text(json.dumps({"error": reason}))
        return Result(failure=reason, invalid=True)
    log.write_text(out)
    if err.strip():
        log.with_suffix(".err").write_text(err)
    if err.startswith(KILLED):
        return Result(failure=KILLED_WHY, killed=True)
    data = _decode(out)
    transcript = None
    if data is None and session and not err.startswith("timed out"):
        # A worker can exit with empty stdout after its last turn.
        data = transcript_result(session, cwd)
        if data:
            transcript = data["transcript"]
    if data is None:
        why = f"{role} output wasn't JSON" + (f" ({err.strip().splitlines()[0]})" if err.strip() else "")
        if session and err.startswith("timed out"):
            why = err.splitlines()[0]
        return Result(failure=why, invalid=True)
    result = _result(data, role)
    result.transcript = transcript
    result.fresh_because = fallback
    if effort_args:
        result.metadata = {"effort": route.effort, "effective_effort": route.effort}
    return result


def run_helper(cmd, *, input, timeout, cwd, env=None, stderr=subprocess.PIPE):
    """subprocess.run() for a helper call, in a process group that kill_workers() can kill.
    A terminal's Ctrl-C does not reach that group. So a KeyboardInterrupt or a timeout here kills
    the group and is raised again. Raises Killed when kill_workers() ended or refused the call."""
    p = _start(cmd, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr,
               encoding="utf-8")
    if p is None:
        raise Killed
    try:
        out, err = p.communicate(input, timeout=timeout)
    except BaseException:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass
        p.communicate()
        raise
    finally:
        with PROCS_LOCK:
            PROCS.discard(p)
    if KILL_ALL.is_set() and p.returncode == -signal.SIGKILL:
        raise Killed
    return subprocess.CompletedProcess(cmd, p.returncode, out, err or "")


GROUP_END_SECONDS = 2  # how long run_gate waits for a group it killed to be gone


def run_gate(cmd, *, cwd, timeout, shell=False, env=None):
    """subprocess.run() for a gate command, in a process group that ends with it.

    Invariants:
    - A timeout or a KeyboardInterrupt kills the whole group and is raised again. The
      TimeoutExpired carries the output captured so far, as subprocess.run()'s does.
    - A gate that ends after kill_workers() ran raises Killed, whatever its exit code. A shell can
      outlive a killed child and exit 0 or 1, so no exit code is a verdict by then.
    - So a caller that gets a result, or a TimeoutExpired, has a real one."""
    p = _start(cmd, shell=shell, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
               text=True, errors="replace")  # gate output may not be UTF-8: never let it crash the verdict
    if p is None:
        raise Killed
    rec = _record_proc(p.pid, cwd)  # T-651: a closed terminal no longer ends the gate with dispatch
    try:
        with p:
            try:
                out, err = p.communicate(timeout=timeout)
            except BaseException as error:
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except OSError:
                    pass
                p.wait()  # not communicate(): a process that left the group may hold the pipes open
                end = time.monotonic() + GROUP_END_SECONDS
                while group_alive(p.pid) and time.monotonic() < end:
                    time.sleep(0.01)
                if KILL_ALL.is_set() and isinstance(error, subprocess.TimeoutExpired):
                    raise Killed from None
                raise
    finally:
        with PROCS_LOCK:
            PROCS.discard(p)
        if rec is not None:
            rec.unlink(missing_ok=True)
    if KILL_ALL.is_set():
        raise Killed
    return subprocess.CompletedProcess(cmd, p.returncode, out, err)


# ---------- gate slots: [gates] jobs (T-902) ----------
# Gates that overlap slow each other down until they time out. With [gates] jobs, at most that many
# gate commands run at once in this checkout. Invariants:
# - Slot n is an flock on <state>/runs/dispatch/gate-slots/<n>.lock. Each take opens its own
#   descriptor, so a slot keeps out other threads and other dispatch processes alike. The system
#   drops an flock when its holder dies, so no slot outlives its holder.
# - Without jobs, gate_slot takes nothing and makes no file.
# - A thread holds at most one slot (asserted): with jobs = 1, a second take would wait for itself.
# - No caller takes a slot under the state lock. Every gate runs outside it (weakening._run_gate,
#   found.base_gate_log, harden.proof_run and their callers), so a waiter never stalls `ergon set`.
# - A waiter polls, so it sees kill_workers() and raises Killed: no verdict, as for a killed gate.
# - The gate's time limit starts once it holds the slot: callers call run_gate inside the slot.
# - The waits add up per thread in slot_waits(), so a row's `seconds` can leave them out (gate_times).
GATE_SLOT_POLL = 0.2  # seconds between two tries of the slots
_SLOT = threading.local()  # .held: this thread holds a slot; .waited: its seconds spent waiting, in total


def gate_slots_dir():
    return _config.RUNS / "dispatch" / "gate-slots"


def slot_waits():
    """The seconds this thread has waited for gate slots so far."""
    return getattr(_SLOT, "waited", 0.0)


def gate_times(start, mark):
    """A history row's `seconds` since `start`, less the slot waits since `mark`, and `waited`, those
    waits, when there were any. Take `start` from time.monotonic() and `mark` from slot_waits()."""
    waited = slot_waits() - mark
    return {"seconds": round(time.monotonic() - start - waited, 1), **({"waited": round(waited, 1)} if waited else {})}


@contextmanager
def gate_slot(tid, what):
    """Hold one of the [gates] jobs slots for a gate command (see above); a no-op without jobs.
    Prints one line when it has to wait. Raises Killed when kill_workers() runs while it waits."""
    jobs = _config.GATE_JOBS
    if not jobs:
        yield
        return
    assert not getattr(_SLOT, "held", False), "a gate waits for a slot while it holds another"
    folder = gate_slots_dir()
    folder.mkdir(parents=True, exist_ok=True)
    start, held, waits = time.monotonic(), None, False
    try:
        while not held:
            if KILL_ALL.is_set():
                raise Killed
            for n in range(jobs):
                f = open(folder / f"{n}.lock", "a")
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    f.close()
                    continue
                except BaseException:
                    f.close()
                    raise
                held = f
                break
            if not held:
                if not waits:
                    print(f"  waiting  {tid}  for a gate slot, all {jobs} in use: {what}", flush=True)
                waits = True
                KILL_ALL.wait(GATE_SLOT_POLL)
        if waits:
            _SLOT.waited = slot_waits() + time.monotonic() - start
        _SLOT.held = True
        yield
    finally:
        _SLOT.held = False
        if held:
            held.close()  # drops the flock


def helper(prompt, model, budget, timeout, **kwargs):
    """Run one helper call under its provider's cap. After a second Ctrl-C it starts no process."""
    from . import budget as caps
    if KILL_ALL.is_set():
        return Result(failure=KILLED_WHY, killed=True)
    route = model if isinstance(model, Route) else Route("claude", model)
    provider = route.cli
    try:
        if provider == "codex" and kwargs.get("read_only_in") is not None:
            return _helper(prompt, route, budget, timeout, **kwargs)
        if provider == "codex":  # a text-only call: the newest proven model of the family
            route = replace(route, model=_codex.proven(route.model))
        elif provider == "claude":
            route = replace(route, model=pin("claude", route.model))
        known = None if provider == "claude" and is_family(route.model) else route.model
        with caps.reserve(provider, budget, timeout, kind="helper", model=known) as call:
            result = _helper(prompt, route, None, timeout, **kwargs)
            if not known:  # a failed lookup launched the alias
                call["model"] = result.model or route.model
            return result
    except Killed:
        return Result(failure=KILLED_WHY, killed=True)
    except caps.Refused as err:
        return _cap_failure(provider, err)


def _helper(prompt, model, budget, timeout, *, read_only_in=None, question=False):
    """Run a helper for a selected route. Only supported read-only project calls get tools."""
    if isinstance(model, Route):
        if model.cli != "claude":
            if model.cli != "codex":
                return Result(failure=_agent_route_failure(model), invalid=True)
            if read_only_in is not None:
                return _codex_reader(model, prompt, read_only_in, timeout, budget=budget)
            try:
                return Result(text=_codex.text(prompt, _codex.proven(model.model), timeout))
            except _codex.TextError as err:
                why = f"Codex text-only call failed: {err}"
                interruption = codex_interruption(str(err)) if err.transport else {}
                return Result(failure=why, invalid=not interruption, **interruption)
        model = model.model
    if not available():
        return Result(failure="`claude` isn't on PATH")
    tools = "Read,Grep,Glob" if read_only_in else ""
    cmd = ["claude", "-p", "--model", model, "--tools", tools]
    if read_only_in:
        cmd += ["--allowedTools", tools, "--permission-mode", "dontAsk"]
    if read_only_in or question:
        cmd.append("--strict-mcp-config")
    cmd += ["--output-format", "json"]
    with tempfile.TemporaryDirectory() as tmp:
        try:
            r = run_helper(cmd, input=prompt, cwd=read_only_in or tmp, timeout=timeout,
                           stderr=subprocess.DEVNULL if question else subprocess.PIPE)
        except subprocess.TimeoutExpired:
            return Result(failure=f"claude took over {timeout // 60} min")
        except OSError as err:
            return Result(failure=f"couldn't run claude: {err}")
    data = _decode(r.stdout)
    if data is None or (question and r.returncode):
        why = r.stderr.strip() or r.stdout.strip() or "no output"
        return Result(failure=f"claude failed ({why[:300]})", invalid=True)
    return _result(data)


def probe(model, budget, timeout):
    route = resolve("easy", fallback=model)
    if route.cli == "claude":
        model = route.model
    with tempfile.TemporaryDirectory() as cwd:
        return run_proc(["claude", "-p", "--model", model, "--max-turns", "1",
                         "--max-budget-usd", str(budget), "--tools", "", "--strict-mcp-config", "--output-format", "stream-json",
                         "--verbose", "Reply: ok"], cwd, timeout)[0]
