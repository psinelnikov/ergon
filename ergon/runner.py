"""Run headless calls. Callers own the prompts and interpret the final text."""
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from . import codex as _codex
from . import codex_worker as _codex_worker
from . import config as _config
from . import gates as _gates
from . import limits as _limits


# Model defaults can change independently of the tier names in signed digests.
DEFAULT_MODELS = {"easy": "haiku", "medium": "sonnet", "hard": "opus"}


@dataclass(frozen=True)
class Route:
    cli: str
    model: Optional[str]


def resolve(tier, *, model=None, fallback=None):
    """Only a tier key has aliases. An explicit model always wins, even when it names the default."""
    tier = _config.difficulty(tier)
    settings = _config.TIER_SETTINGS.get(tier, {})
    cli = settings.get("cli", "claude")
    chosen = model if model is not None else settings.get("model")
    if chosen is None and cli == "claude":
        chosen = fallback or DEFAULT_MODELS[tier]
    return Route(cli, chosen)


def available():
    return bool(shutil.which("claude"))


def route_fields(route):
    return {"cli": route.cli, **({"model": route.model} if route.model else {})}


def codex_home(cwd):
    key = hashlib.sha256(os.fsencode(Path(cwd).resolve())).hexdigest()
    return _config.RUNS / "codex-workers" / key


def codex_session(cwd, session):
    return _codex_worker.session_context(codex_home(cwd), cwd, session)


def codex_interruption(text, status=None, retry_after=None):
    """Classify terminal provider failures without using token counts."""
    if status == 429 or re.search(
            r"usage limit|rate limit|too many requests|(?:status|HTTP)[: ]+429", text, re.I):
        return {"limited": {"cli": "codex", "text": text[:200], "resets_at": retry_after}}
    if status is None and re.search(
            r"waiting for network|connection failed|error sending request|network is unreachable", text, re.I):
        return {"offline": {"cli": "codex", "text": text[:200]}}
    return {}


KILLED = "ergon: killed"
PROCS, PROCS_LOCK, KILL_ALL = set(), threading.Lock(), threading.Event()


def kill_workers():
    """Second Ctrl-C: kill every running worker (and its process group) and refuse new ones."""
    KILL_ALL.set()
    with PROCS_LOCK:
        for p in list(PROCS):
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except OSError:
                pass


# ---------- the process groups run_proc started (T-651) ----------
# A worker runs in a session of its own (start_new_session), so a dispatch killed with kill -9 leaves
# it running, maybe still writing in its worktree. run_proc writes one record per process it starts,
# <state>/runs/dispatch/procs/<pgid>.json with the group and its cwd, and removes it when the process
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


def run_proc(cmd, cwd, timeout, *, isolated_env=None):
    """Run a worker in its own session (a terminal Ctrl-C doesn't reach it) so the dispatcher
    decides what an interrupt means. Returns (stdout, stderr); stderr starts with KILLED if
    kill_workers() ended it. A KeyboardInterrupt (Ctrl-C outside dispatch's own SIGINT handler:
    breakdown, finish --resolve) kills the worker's process group, so the call stops spending,
    and is raised again for the caller (cli.main turns it into one line).

    The agent's environment names this project's main checkout (config.MAIN_CHECKOUT_ENV, T-490):
    an agent shell's `ergon set`/`new` take config and state from there, not from its worktree's
    `.git` file, which it can rewrite."""
    home = getattr(_config, "HOME", None)  # None before configure(): the limits probe may run first
    env = isolated_env if isolated_env is not None else (
        {**os.environ, _config.MAIN_CHECKOUT_ENV: str(home)} if home else None)
    if env is not None:  # the worker guard's own worktree (gates.outside_worktree_reason, T-634)
        env[_gates.WORKTREE_ENV] = str(Path(cwd).resolve())
    with PROCS_LOCK:
        if KILL_ALL.is_set():
            return "", KILLED
        options = {"stdin": subprocess.DEVNULL} if isolated_env is not None else {}
        p = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, start_new_session=True, env=env, **options)
        PROCS.add(p)
    rec = _record_proc(p.pid, cwd)  # T-651: outlives a dispatch killed while p runs
    try:
        out, err = p.communicate(timeout=timeout)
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
    (budget_cap's "N%/7d" measures against it)."""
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
        info = d.get("rate_limit_info") or {}
        w = (info.get("unifiedWindows") or {}).get("five_hour")
        if not w and info.get("rateLimitType") == "five_hour" and "utilization" in info:
            w = {"utilization": info["utilization"], "resetsAt": info.get("resetsAt")}
        if isinstance(w, dict) and isinstance(w.get("utilization"), (int, float)):
            win = {"utilization": float(w["utilization"]), "resets_at": w.get("resetsAt")}
            wk = (info.get("unifiedWindows") or {}).get("seven_day")
            if isinstance(wk, dict) and isinstance(wk.get("utilization"), (int, float)):
                win["seven_day"] = {"utilization": float(wk["utilization"]), "resets_at": wk.get("resetsAt")}
    return dict(win, cost=cost) if win else None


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
                  limited=_limits.stop(data), offline=_limits.unreachable(data))


def _budget(cmd, budget):
    if budget:
        cmd += ["--max-budget-usd", str(budget)]


def codex_budget_failure(budget, cap_settings):
    caps = list(cap_settings)
    if _config.BUDGET_CAP:
        caps.append("budget_cap")
    if budget is not None and not caps:
        caps.append("--budget")
    if caps:
        return f"Codex cannot enforce the spending cap set by {', '.join(dict.fromkeys(caps))}"
    return None


def _agent_route_failure(route, role, budget, cap_settings):
    if route.cli != "codex":
        return f"unsupported agent CLI {route.cli!r}"
    capped = codex_budget_failure(budget, cap_settings)
    if capped:
        return capped
    return 'cli = "codex" requires a verified read-only tool allowlist for project calls'


def _codex_worker_result(out, err, resume):
    if err.startswith(KILLED):
        return Result(failure="killed by a second Ctrl-C", killed=True)
    if err.startswith("timed out"):
        return Result(failure=err.splitlines()[0], invalid=True)
    events = [_decode(line) for line in out.splitlines()]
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


def _run_codex_worker(route, prompt, cwd, timeout, log, instructions, resume, fresh_prompt):
    from . import worker as _worker
    from . import gitops as _gitops

    cwd = Path(cwd).resolve()
    home = codex_home(cwd)
    fallback = None
    try:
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
        cmd = [binary, "exec", "--json", "--strict-config", "--ignore-rules", "-C", str(cwd)]
        model = route.model
        policy_hash = _codex_worker.policy_hash(home)
        if resume:
            context = _codex_worker.session_context(home, cwd, resume)
            if not context or context["policy_hash"] != policy_hash or context["configured_model"] != model:
                fallback = "the Codex session no longer matches the worker settings"
                if fresh_prompt is None:
                    raise _codex_worker.PolicyError(fallback)
                resume, prompt = None, fresh_prompt
            else:
                model = context["model"]
        if model:
            cmd.extend(["--model", model])
        if resume:
            cmd.extend(["resume", resume])
        text = ("Tracker state is read-only. Send FOUND and QUESTION lines to the dispatcher.\n\n"
                + instructions + "\n\n" + prompt)
        out, err = run_proc([*cmd, "--", text], cwd, timeout, isolated_env=env)
    except (_codex_worker.PolicyError, _gitops.GitError, OSError, ValueError) as error:
        reason = f'cli = "codex" worker launch refused: {error}'
        log.write_text(json.dumps({"error": reason}))
        return Result(failure=reason, invalid=True)
    log.write_text(out)
    if err.strip():
        log.with_suffix(".err").write_text(err)
    result = _codex_worker_result(out, err, resume)
    result.fresh_because = fallback
    if result.session:
        try:
            context = _codex_worker.save_session(home, cwd, result.session, route.model, policy_hash)
        except OSError:
            context = None
        if context:
            result.metadata = {key: context[key] for key in ("model", "effort") if context.get(key)}
    return result


def agent(role, prompt, cwd, timeout, log, *, agents, name, permission, settings, budget,
          allow=None, deny=None, resume=None, route=None, cap_settings=(), fresh_prompt=None):
    """Run a named agent. Fresh and resumed workers have identical guard and sandbox settings."""
    if route is not None and route.cli != "claude":
        if route.cli == "codex" and role == "worker" and not codex_budget_failure(budget, cap_settings):
            if permission in ("auto", "never"):
                instructions = agents.get(name, {}).get("prompt", "")
                return _run_codex_worker(route, prompt, cwd, timeout, log, instructions, resume, fresh_prompt)
            refusal = f'cli = "codex" cannot honor --permission-mode {permission}'
        else:
            refusal = _agent_route_failure(route, role, budget, cap_settings)
        log.write_text(json.dumps({"error": refusal}))
        return Result(failure=refusal, invalid=True)
    cmd = ["claude", "-p", "--agents", json.dumps(agents), "--agent", name, "--permission-mode", permission]
    if allow is not None:
        cmd += ["--allowedTools", ",".join(allow), "--disallowedTools", ",".join(deny)]
    cmd += ["--settings", settings]
    session = None
    if role == "worker":
        # Never load MCP servers from the user or project into a worker.
        cmd.append("--strict-mcp-config")
        session = resume or str(uuid.uuid4())
    cmd += ["--output-format", "json"]
    if session:
        cmd += ["--resume" if resume else "--session-id", session]
    _budget(cmd, budget)
    try:
        out, err = run_proc(cmd + [prompt], cwd, timeout)
    except OSError as error:
        reason = f"could not launch claude: {error.strerror or error}"
        log.write_text(json.dumps({"error": reason}))
        return Result(failure=reason, invalid=True)
    log.write_text(out)
    if err.strip():
        log.with_suffix(".err").write_text(err)
    if err.startswith(KILLED):
        return Result(failure="killed by a second Ctrl-C", killed=True)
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
    return result


def _question(cmd, prompt, cwd, timeout):
    """Isolate the interactive epic question so Ctrl-C also ends its children."""
    p = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, encoding="utf-8", start_new_session=True)
    try:
        out = p.communicate(prompt, timeout=timeout)[0]
    except BaseException:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass
        p.communicate()
        raise
    return subprocess.CompletedProcess(cmd, p.returncode, out, "")


def helper(prompt, model, budget, timeout, *, read_only_in=None, question=False, cap_settings=()):
    """Run a helper for a selected route. Only supported read-only project calls get tools."""
    if isinstance(model, Route):
        if model.cli != "claude":
            if read_only_in is not None or model.cli != "codex":
                return Result(failure=_agent_route_failure(model, "helper", budget, cap_settings), invalid=True)
            capped = codex_budget_failure(budget, cap_settings)
            if capped:
                return Result(failure=capped, invalid=True)
            try:
                return Result(text=_codex.text(prompt, model.model, timeout))
            except _codex.TextError as err:
                why = f"Codex text-only call failed: {err}"
                interruption = codex_interruption(
                    str(err), status=err.status, retry_after=err.retry_at) if err.transport else {}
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
    _budget(cmd, budget)
    with tempfile.TemporaryDirectory() as tmp:
        try:
            if question:
                r = _question(cmd, prompt, tmp, timeout)
            else:
                r = subprocess.run(cmd, input=prompt, cwd=read_only_in or tmp, capture_output=True,
                                   text=True, timeout=timeout)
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
                         "--max-budget-usd", str(budget), "--output-format", "stream-json",
                         "--verbose", "Reply: ok"], cwd, timeout)[0]
