"""Shared fixtures for the tests: the fake `claude`, Project and DispatchProject, and small helpers.

The tests themselves live in a tests/test_<module>.py per module (T-436). Each builds a throwaway
git repo and drives the real CLI.

Run: python3 tests/run_parallel.py (in parallel), or python3 -m unittest discover -s tests
"""


import atexit


import ctypes


import datetime


import functools


import json


import os


import re


import shutil


import signal


import subprocess


import sys


import tempfile


import time


import textwrap


import unittest


from pathlib import Path


ERGON = Path(__file__).resolve().parent.parent / "ergon"


SKILL_DIR = ERGON.parent / "skills" / "ergon"


def skill_docs():
    """The guide: SKILL.md (the core every session loads) plus the reference files next to it
    (T-405), so a fact moved out of the core still counts as documented."""
    return "\n\n".join(f.read_text() for f in [SKILL_DIR / "SKILL.md"]
                       + sorted(f for f in SKILL_DIR.glob("*.md") if f.name != "SKILL.md"))


sys.path.insert(0, str(ERGON.parent))


# The fixtures below import test_shared by its bare name, which only resolves with tests/ on the path.
sys.path.insert(0, str(Path(__file__).resolve().parent))


import ergon  # noqa: E402
import forkcli  # noqa: E402

# T-417: no git auto-maintenance in the tests' throwaway repos. After most commits, fetches and pushes git starts
# `git maintenance run --auto` (and a receiving repo `gc --auto`), which finds nothing to do in a repo this small:
# ~6% of the git processes a shared-state test starts. Set in this process's environment, so every git the tests
# and the ergon they run start inherits it (clean_env copies it); nothing a test checks reads it.
os.environ.update(GIT_CONFIG_COUNT="3", GIT_CONFIG_KEY_0="maintenance.auto", GIT_CONFIG_VALUE_0="false",
                  GIT_CONFIG_KEY_1="gc.auto", GIT_CONFIG_VALUE_1="0",
                  GIT_CONFIG_KEY_2="receive.autogc", GIT_CONFIG_VALUE_2="false")


# The interpreter line of the fakes dispatch runs many times per test (claude, caffeinate). -S skips
# site and its sitecustomize, half of Python's start here (T-408); they use the standard library only.
FAKE_SHEBANG = f"#!{sys.executable} -S"


# T-903: the shell for the fakes that only print a few lines. Python takes 20 to 35 ms of CPU to start, dash 3.
FAKE_SH = "/bin/dash" if os.path.exists("/bin/dash") else "/bin/sh"


def probe_first(script, answer, python_if_set=()):
    """`script`, a Python fake `claude`, with the shell giving its answer to dispatch's usage-window probe (T-903).
    Most calls to a fake `claude` are that probe (`--max-turns`), and its answer is a few constant lines.

    `answer` is those lines, with $five and $seven for the times the two windows reset. Python still answers a call
    with `--agent`, and one that has a variable of `python_if_set` in its environment.

    Invariant: where `script` can answer the probe itself, as FAKE_CLAUDE can, `answer` is what it prints.
    TestFakeClaudeProbe checks that.

    The file is both languages. For sh, the first two quotes are empty and `:` does nothing, and `exec` ends the
    script. For Python, all of it up to the closing quotes is one string. So `answer` must not hold three quotes."""
    body = script.partition("\n")[2]
    unset = "".join(f"${{{name}+x}}" for name in python_if_set)
    return f"""#!{FAKE_SH}
''':'
probe=
for a in "$@"; do
  case $a in --max-turns) probe=yes ;; --agent) probe=no; break ;; esac
done
if [ "$probe{unset}" = yes ] && now=$(/bin/date +%s); then
  five=$(((now / 18000 + 1) * 18000)) seven=$(((now / 604800 + 1) * 604800))
  while read -r line; do echo "$line"; done <<END
{answer}
END
  exit
fi
exec {FAKE_SHEBANG[2:]} "$0" "$@"
'''
""" + body


FAKE_CLAUDE = probe_first(r'''#!/usr/bin/env python3
"""Stands in for `claude -p`: commits a change citing the task, in the task worktree and in
any companion worktree inside it, then reports RESULT: done. As the task-review agent it
reports $FAKE_REVIEW (default REVIEW: pass; $FAKE_REVIEWS, |-separated, gives the nth review the
nth verdict, the last repeating) and appends its model and prompt to $FAKE_SEEN. With
$FAKE_TRANSCRIPT_AGE set, a worker leaves a transcript under $CLAUDE_CONFIG_DIR/projects (default
$HOME/.claude/projects, as Claude Code does) whose last request is that many seconds old and
holds $FAKE_CONTEXT tokens (default 1000). With $FAKE_ASK set, a worker whose prompt carries no
answer yet commits, then ends with $FAKE_ASK (QUESTION lines) and RESULT: asking. Called
without --agent it is dispatch's 5-hour-window probe: it counts itself in $FAKE_PROBES and, with
$FAKE_FIVE_HOUR set (|-separated utilizations, the nth probe the nth, the last repeating), streams
a rate_limit_event (with the weekly window at $FAKE_SEVEN_DAY too, when set); without it,
no window, as on an API key. With $FAKE_PROBE_LIMIT the probe
itself ends the way a still-limited login does ($FAKE_LIMIT_TEXT), until the epoch reset that text
ends with (if any) has passed. A worker writes its task ID over
$FAKE_SHARED (and $FAKE_PUB_SHARED in the companion) too, so two tasks conflict. With $FAKE_NESTED (a
gitlink path) it commits in that nested worktree first, so its own commit bumps the gitlink ($FAKE_BUMP
= no commits there only after it, stale both before and after). It sleeps
$FAKE_SLEEP_<TIER> first. Any agent call (not the probe) sleeps $FAKE_SLEEP first, then with $FAKE_HOLD set
waits until that file exists (at most 120s), so a test keeps it running exactly until it has checked what it
needs (T-417: a fixed sleep cost its full length every run, and was too short under load). Handed a conflict round, it merges each base named and keeps both sides
of each conflicted file (a conflicted gitlink: it merges main in that nested worktree and stages the
bump), then ends $FAKE_CONFLICT_RESULT (default RESULT: done), and so does an
epic's resolver (its prompt names the epic where a task's names the task); $FAKE_CONFLICT
= markers commits the markers, nomerge aborts the merge and commits something else, and still
lands a conflicting commit on the main checkout's trunk after merging ($FAKE_CONFLICT_ADD: a line it adds to each file it resolves). With $FAKE_CONFLICT_ASK
(QUESTION lines) a conflict round asks before merging, and the answered worker does the merge
(main, in its own worktree, if the prompt names no base), as does a session resumed after the usage
limit stopped it in a conflict round. With $FAKE_WEAKEN =
"<path>|<line>" its first run appends that line to that file too; with $FAKE_UNWEAKEN a fix round
the weakening check asked for puts the file back as main has it. $FAKE_EDIT_TOUCHES rewrites its
own task file's touches: in the main checkout to that list. $FAKE_WRITE = "<path>|<text>" has its
first run overwrite that file with that line. With $FAKE_REPRO = "<dest>|<src>" a fix round the
harden proof asked for copies the file src to dest and commits it. $FAKE_EVIDENCE =
"<path>|<caption>[|file|symlink|none];..." has a worker write each file (a symlink to /etc/hosts, or
nothing), commit it and end with an EVIDENCE: line each, on every run, or with $FAKE_EVIDENCE_FIX only
when asked again for its evidence. $FAKE_DECIDED = "<line>;..." ends every worker run with a DECIDED: line each. $FAKE_WRITES = "<path>|<line>;..." has its first run write each
file as that one line (a line of "-" deletes the file), and $FAKE_PROVE_FIX, in the same form, has a
fix round the red-on-base proof asked for write those files, commit them and end RESULT: done.
A $FAKE_STOPS kind `limit`, or a $FAKE_REVIEWS verdict `LIMIT`, ends the call the way the plan's
usage limit does (is_error, a 429, the message $FAKE_LIMIT_TEXT) without committing anything. With
$FAKE_LIMIT_IN = <secs> the message's reset is that long after the first worker's stop, kept in
$FAKE_LIMIT_AT, so a slow start can't put it in the past; before that stop the probe isn't limited.
A probe stops reporting the limit once the reset its message names has passed, as a real login does.
$FAKE_SILENT has a fresh worker commit and exit with empty stdout; = transcript leaves its final
message (RESULT: done, cost $0.25) in a transcript at its --session-id path first. Given --input-format
without --agent, it is the model lookup: it lists claude-<family>-5-5 for each family and does nothing else."""
import json, os, re, subprocess, sys, time
#LOOKUP
def limit_text(stop=False):
    if os.environ.get("FAKE_LIMIT_IN"):
        at_file = os.environ["FAKE_LIMIT_AT"]
        if not os.path.exists(at_file):
            if not stop:
                return None
            open(at_file, "w").write(str(int(time.time() + float(os.environ["FAKE_LIMIT_IN"]))))
        return f"Claude AI usage limit reached|{open(at_file).read().strip()}"
    return os.environ.get("FAKE_LIMIT_TEXT", "You've hit your 5-hour limit \u00b7 resets 10pm")
def limit_stop():
    print(json.dumps({"type": "result", "subtype": "success", "is_error": True, "terminal_reason": "api_error",
                      "api_error_status": 429, "session_id": "s-1", "total_cost_usd": 0.01,
                      "result": limit_text(stop=True)}))
    sys.exit()
if "--max-turns" not in sys.argv and "--agent" not in sys.argv and "--tools" in sys.argv and sys.argv[sys.argv.index("--tools") + 1] == "":
    # a no-tools call: T-642's intent classifier answers $FAKE_INTENT (default correction; `fail` fails it)
    _prompt = sys.stdin.read()
    if _prompt.startswith("You classify how a follow-up task relates"):
        _rel = os.environ.get("FAKE_INTENT", "correction")
        print(json.dumps({"type": "result", "is_error": _rel == "fail", "result": _rel, "total_cost_usd": 0}))
        sys.exit()
    sys.stdin = open(os.devnull)
if "--agent" not in sys.argv:
    n = 0
    if os.environ.get("FAKE_PROBES"):
        n = len(open(os.environ["FAKE_PROBES"]).read()) if os.path.exists(os.environ["FAKE_PROBES"]) else 0
        open(os.environ["FAKE_PROBES"], "a").write("p")
    stopped = False
    if os.environ.get("FAKE_PROBE_LIMIT"):
        text = limit_text()
        reset = re.search(r"\|(\d+)$", text or "")
        if text and not (reset and int(reset[1]) <= time.time()):
            stopped = True
    if os.environ.get("FAKE_WINDOW_STEP"):
        count = int(open(os.environ["FAKE_WINDOW_COUNT"]).read()) if os.path.exists(os.environ["FAKE_WINDOW_COUNT"]) else 0
        os.environ["FAKE_FIVE_HOUR"] = str(min(0.99, 0.1 + count * float(os.environ["FAKE_WINDOW_STEP"])))
    seq = [x for x in os.environ.get("FAKE_FIVE_HOUR", "0.1").split("|") if x]
    if seq:
        u, resets = float(seq[min(n, len(seq) - 1)]), int(os.environ.get("FAKE_RESETS_" + str(n), str((int(time.time()) // 18000 + 1) * 18000)))
        print(json.dumps({"type": "system", "subtype": "init"}))
        wins = {"five_hour": {"utilization": u, "resetsAt": resets, "status": "allowed"}}
        if os.environ.get("FAKE_SEVEN_DAY", "0.1"):
            wins["seven_day"] = {"utilization": float(os.environ.get("FAKE_SEVEN_DAY", "0.1")),
                                 "resetsAt": (int(time.time()) // 604800 + 1) * 604800}
        print(json.dumps({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "unifiedWindows": wins}}))
    if stopped:
        limit_stop()
    print(json.dumps({"type": "result", "result": "ok", "total_cost_usd": 0}))
    sys.exit()
if os.environ.get("FAKE_WINDOW_STEP"):
    count_file = os.environ["FAKE_WINDOW_COUNT"]
    count = int(open(count_file).read()) if os.path.exists(count_file) else 0
    role = sys.argv[sys.argv.index("--agent") + 1]
    open(count_file, "w").write(str(count + (2 if role == "task-review" else 1)))
time.sleep(float(os.environ.get("FAKE_SLEEP", "0")))
if os.environ.get("FAKE_HOLD"):  # wait until the test makes that file (bounded: a broken test doesn't hang)
    _end = time.time() + 120
    while not os.path.exists(os.environ["FAKE_HOLD"]) and time.time() < _end:
        time.sleep(0.05)
prompt = sys.argv[-1]
tier = sys.argv[sys.argv.index("--agent") + 1].replace("task-", "").upper()
resume = sys.argv[sys.argv.index("--resume") + 1] if "--resume" in sys.argv else None
nth = 0
if os.environ.get("FAKE_SEEN"):
    if os.path.exists(os.environ["FAKE_SEEN"]):
        nth = sum('"agent": "REVIEW"' in l for l in open(os.environ["FAKE_SEEN"]))
    agents = json.loads(sys.argv[sys.argv.index("--agents") + 1])
    with open(os.environ["FAKE_SEEN"], "a") as f:
        f.write(json.dumps({"agent": tier, "model": agents["task-" + tier.lower()]["model"], "prompt": prompt,
                            "resume": resume,
                            "session_id": sys.argv[sys.argv.index("--session-id") + 1] if "--session-id" in sys.argv else None}) + "\n")
if tier == "REVIEW":
    if os.environ.get("FAKE_REVIEW_COMMIT"):
        subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", "sneaky"], check=True)
    seq = os.environ.get("FAKE_REVIEWS", "").split("|") if os.environ.get("FAKE_REVIEWS") else None
    verdict = seq[min(nth, len(seq) - 1)] if seq else os.environ.get("FAKE_REVIEW", "REVIEW: pass")
    if verdict == "LIMIT":
        limit_stop()
    print(json.dumps({"result": "looked\n" + verdict, "session_id": "r-1", "total_cost_usd": 0.02}))
    sys.exit()
if tier in ("BREAKDOWN", "DIAGNOSE"):  # the read-only agents: task-breakdown replies $FAKE_BREAKDOWN and logs its
    # call to $FAKE_BREAKDOWN_SEEN; task-diagnose the same with $FAKE_DIAGNOSE, $FAKE_DIAGNOSE_SEEN and so on
    p = "FAKE_" + tier
    if os.environ.get(p + "_SEEN"):
        with open(os.environ[p + "_SEEN"], "a") as f:
            f.write(json.dumps({"argv": sys.argv[1:-1], "prompt": prompt, "cwd": os.getcwd()}) + "\n")
    if os.environ.get(p + "_WRITE"):  # an agent that doesn't stay read-only
        open(os.environ[p + "_WRITE"], "a").write("oops\n")
    # $FAKE_BREAKDOWN_TOOLS: tool calls (a JSON list of {tool_name, tool_input}) as if the allowlist let them
    # through. As in Claude Code, each runs only if no PreToolUse hook in --settings denies it; each call and
    # the reasons it was denied go to $FAKE_BREAKDOWN_DECISIONS.
    for call in json.loads(os.environ.get(p + "_TOOLS") or "[]"):
        denied = []
        for m in json.loads(sys.argv[sys.argv.index("--settings") + 1])["hooks"]["PreToolUse"]:
            if m["matcher"] in ("*", "") or re.fullmatch(m["matcher"], call["tool_name"]):
                for h in m["hooks"]:
                    r = subprocess.run(h["command"], shell=True, capture_output=True, text=True,
                                       input=json.dumps(dict(call, cwd=os.getcwd())))
                    # As in Claude Code: exit 2 blocks, stderr is the reason (stdout ignored); exit 0 reads the
                    # JSON on stdout; any other status is a non-blocking error (the call runs).
                    if r.returncode == 2:
                        denied.append(r.stderr.strip())
                    elif r.returncode == 0 and r.stdout.strip() and json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny":
                        denied.append(json.loads(r.stdout)["hookSpecificOutput"]["permissionDecisionReason"])
        if not denied and call["tool_name"] == "Bash":
            subprocess.run(call["tool_input"]["command"], shell=True, capture_output=True)
        elif not denied and call["tool_name"] == "Write":
            open(call["tool_input"]["file_path"], "w").write(call["tool_input"].get("content", ""))
        with open(os.environ[p + "_DECISIONS"], "a") as f:
            f.write(json.dumps({"call": call, "denied": denied}) + "\n")
    print(json.dumps({"result": os.environ.get(p, "nothing\nRESULT: blocked — no reply set"),
                      "session_id": tier[0].lower() + "-1", "total_cost_usd": 0.05}))
    sys.exit()
if os.environ.get("FAKE_TRANSCRIPT_AGE"):
    import datetime
    d = os.path.join(os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude"), "projects", re.sub(r"[^A-Za-z0-9]", "-", os.getcwd()))
    os.makedirs(d, exist_ok=True)
    at = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=float(os.environ["FAKE_TRANSCRIPT_AGE"]))
    entry = {"type": "assistant", "timestamp": at.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
             "message": {"id": "m1", "usage": {"input_tokens": int(os.environ.get("FAKE_CONTEXT", "1000"))}}}
    with open(os.path.join(d, "s-1.jsonl"), "w") as f:
        f.write(json.dumps(entry, separators=(",", ":")) + "\n")
if os.environ.get("FAKE_STOPS"):  # nth worker call: nojson (what a timeout leaves), error, noresult or ok
    cf = os.environ["FAKE_STOPS_FILE"]
    n = len(open(cf).read()) if os.path.exists(cf) else 0
    open(cf, "a").write("x")
    seq = os.environ["FAKE_STOPS"].split("|")
    kind = seq[min(n, len(seq) - 1)]
    if kind == "nojson":
        print("garbage"); sys.exit()
    if kind == "limit":
        limit_stop()
    if kind == "error":
        print(json.dumps({"is_error": True, "subtype": "error_during_execution", "result": "boom", "session_id": "s-1",
                          "total_cost_usd": 0.01})); sys.exit()
    if kind == "noresult":
        print(json.dumps({"result": "I ran out of steam", "session_id": "s-1", "total_cost_usd": 0.01})); sys.exit()
tid = re.search(r"(?:dispatched|work|asked) on ([TE]-\d+)", prompt).group(1)  # E-: an epic's resolver
if ("conflicts with its base" in prompt or "It stopped in conflict round" in prompt
        or (os.environ.get("FAKE_CONFLICT_ASK") and "answered" in prompt)):
    if os.environ.get("FAKE_CONFLICT_ASK") and "answered" not in prompt:  # ask before merging anything
        print(json.dumps({"result": "which side?\n" + os.environ["FAKE_CONFLICT_ASK"] + "\nRESULT: asking",
                          "session_id": "s-1", "total_cost_usd": 0.01}))
        sys.exit()
    mode = os.environ.get("FAKE_CONFLICT", "resolve")
    for tree, base in (re.findall(r"`git -C (\S+) log --oneline \S+?\.\.(\S+)`", prompt) or [(".", "main")]):
        own = os.path.realpath(tree) == os.path.realpath(os.getcwd())
        msg = f"Merge {base} ({tid})" if own else f"Merge {base}"
        r = subprocess.run(["git", "-C", tree, "merge", "--no-edit", base], capture_output=True, text=True)
        if mode == "nomerge":
            subprocess.run(["git", "-C", tree, "merge", "--abort"], capture_output=True)
            open(os.path.join(tree, f"{tid}.txt"), "a").write("again\n")
            subprocess.run(["git", "-C", tree, "add", f"{tid}.txt"], check=True)  # an epic's resolver has none tracked yet
            subprocess.run(["git", "-C", tree, "commit", "-qam", f"Try again ({tid})" if own else "Try again"], check=True)
            continue
        if r.returncode:
            names = subprocess.run(["git", "-C", tree, "diff", "--name-only", "--diff-filter=U"],
                                   capture_output=True, text=True).stdout.split()
            for name in names:
                path = os.path.join(tree, name)
                if os.path.isdir(path):  # a gitlink: merge the nested trunk there, commit, then stage the bump
                    subprocess.run(["git", "-C", path, "merge", "--no-edit", "-m", f"Merge main ({tid})", "main"],
                                   check=True, capture_output=True)
                    subprocess.run(["git", "-C", tree, "add", name], check=True)
                    continue
                if mode != "markers":
                    keep = [l for l in open(path) if not l.startswith(("<<<<<<< ", "=======", ">>>>>>> "))]
                    open(path, "w").writelines(keep + [os.environ.get("FAKE_CONFLICT_ADD", "")])
            subprocess.run(["git", "-C", tree, "add", "-A"], check=True)
            subprocess.run(["git", "-C", tree, "commit", "-qm", msg], check=True)
    if mode == "still":  # another task lands a conflicting change meanwhile
        common = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
                                capture_output=True, text=True).stdout.strip()
        root = os.path.dirname(common)
        open(os.path.join(root, os.environ["FAKE_SHARED"]), "w").write("third\n")
        subprocess.run(["git", "-C", root, "commit", "-qm", "Meanwhile", "--", os.environ["FAKE_SHARED"]], check=True)
    print(json.dumps({"result": "merged\n" + os.environ.get("FAKE_CONFLICT_RESULT", "RESULT: done"),
                      "session_id": "s-1", "total_cost_usd": 0.01}))
    sys.exit()
time.sleep(float(os.environ.get("FAKE_SLEEP_" + tier, "0")))
if resume and os.environ.get("FAKE_UNWEAKEN") and "weakening check" in prompt:
    wpath = os.environ["FAKE_WEAKEN"].partition("|")[0]
    if subprocess.run(["git", "cat-file", "-e", f"main:{wpath}"], capture_output=True).returncode == 0:
        subprocess.run(["git", "checkout", "main", "--", wpath], check=True)
    else:
        subprocess.run(["git", "rm", "-q", wpath], check=True)
    subprocess.run(["git", "commit", "-qm", f"Put the gate back ({tid})"], check=True)
    print(json.dumps({"result": "reverted\nRESULT: done", "session_id": resume, "total_cost_usd": 0.01}))
    sys.exit()
if resume and os.environ.get("FAKE_REPRO") and "harden proof" in prompt:
    dest, _, src = os.environ["FAKE_REPRO"].partition("|")
    os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
    open(dest, "w").write(open(src).read())
    subprocess.run(["git", "add", dest], check=True)
    subprocess.run(["git", "commit", "-qm", f"Add a reproduction ({tid})"], check=True)
    print(json.dumps({"result": "reproduced\nRESULT: done", "session_id": resume, "total_cost_usd": 0.01}))
    sys.exit()
def write_files(spec):
    for ent in (x for x in spec.split(";") if x):
        wpath, _, wline = ent.partition("|")
        if wline == "-":
            os.remove(wpath)
        else:
            os.makedirs(os.path.dirname(wpath) or ".", exist_ok=True)
            open(wpath, "w").write(wline + "\n")
if resume and os.environ.get("FAKE_PROVE_FIX") and "red-on-base proof" in prompt:
    write_files(os.environ["FAKE_PROVE_FIX"])
    subprocess.run(["git", "add", "-A"], check=True)
    subprocess.run(["git", "commit", "-qm", f"Make the test fail on the base ({tid})"], check=True)
    print(json.dumps({"result": "tested\nRESULT: done", "session_id": resume, "total_cost_usd": 0.02}))
    sys.exit()
if resume and os.environ.get("FAKE_FIX_NOTHING"):
    print(json.dumps({"result": "nothing to change\nRESULT: done", "session_id": resume, "total_cost_usd": 0.01}))
    sys.exit()
if resume and os.environ.get("FAKE_PREMISE_RESULT") and "Suspect the premise" in prompt:  # T-384's premise round
    print(json.dumps({"result": os.environ["FAKE_PREMISE_RESULT"], "session_id": resume, "total_cost_usd": 0.01}))
    sys.exit()
if resume and os.environ.get("FAKE_FIX_RESULT"):  # a fix round that changes nothing and ends so
    print(json.dumps({"result": os.environ["FAKE_FIX_RESULT"], "session_id": resume, "total_cost_usd": 0.01}))
    sys.exit()
def commit(where, msg, shared=None):
    with open(os.path.join(where, f"{tid}.txt"), "a") as f:
        f.write("work\n")
    if shared and not resume and "An earlier attempt" not in prompt:  # the first run only
        open(os.path.join(where, shared), "w").write(tid + "\n")
    subprocess.run(["git", "-C", where, "add", "-A"], check=True)
    subprocess.run(["git", "-C", where, "commit", "-qm", msg], check=True)
if os.environ.get("FAKE_WEAKEN") and not resume and "An earlier attempt" not in prompt:
    wpath, _, wline = os.environ["FAKE_WEAKEN"].partition("|")
    os.makedirs(os.path.dirname(wpath) or ".", exist_ok=True)
    open(wpath, "a").write(wline + "\n")
if os.environ.get("FAKE_WRITE") and not resume and "An earlier attempt" not in prompt:
    wpath, _, wline = os.environ["FAKE_WRITE"].partition("|")
    open(wpath, "w").write(wline + "\n")
if os.environ.get("FAKE_WRITES") and not resume and "An earlier attempt" not in prompt:
    write_files(os.environ["FAKE_WRITES"])
if os.environ.get("FAKE_EDIT_TOUCHES"):  # a worker widening its own touches: to cover what it did
    common = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
                            capture_output=True, text=True).stdout.strip()
    import glob
    for f in glob.glob(os.path.join(os.path.dirname(common), ".ergon/tasks", "**", tid + "-*.md"), recursive=True):
        text = open(f).read()
        open(f, "w").write(re.sub(r"^touches:.*$", "touches: [" + os.environ["FAKE_EDIT_TOUCHES"] + "]", text,
                                  count=1, flags=re.M))
evidence = ""
if os.environ.get("FAKE_EVIDENCE") and (not os.environ.get("FAKE_EVIDENCE_FIX") or "its evidence" in prompt):
    for ent in os.environ["FAKE_EVIDENCE"].split(";"):
        path, caption, kind = (ent.split("|") + ["", "file"][len(ent.split("|")) - 1:])[:3]
        if kind == "file":
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            open(path, "wb").write(b"\x89PNG\x00fake" if path.endswith(".png") else b"3 passed\n")
        elif kind == "symlink":
            os.symlink("/etc/hosts", path)
        evidence += f"EVIDENCE: {path} \u2014 {caption}\n"
evidence += "".join(f"DECIDED: {d}\n" for d in os.environ.get("FAKE_DECIDED", "").split(";") if d)  # T-385
nest = os.environ.get("FAKE_NESTED")  # a nested repo's worktree (gitlink) in the task's: commit there too
nest = nest if nest and os.path.exists(os.path.join(nest, ".git")) else None
bump = os.environ.get("FAKE_BUMP", "yes")  # yes: commit the bump; no: none; stale: commit there again after it
if nest and bump != "no":
    commit(nest, f"Do the nested thing ({tid})")
commit(".", f"Do the thing ({tid})", os.environ.get("FAKE_SHARED"))  # `git add -A` takes the gitlink bump
if nest and bump != "yes":
    commit(nest, f"More nested work ({tid})")
pub = os.path.join("pub", "src")
if os.path.isdir(pub):
    commit(pub, os.environ.get("FAKE_PUB_MSG", "Do the public thing").replace("{id}", tid), os.environ.get("FAKE_PUB_SHARED"))
if os.environ.get("FAKE_DIRTY"):
    open(f"{tid}.txt", "a").write("more\n")
found = "".join(f"FOUND: {x}\n" for x in os.environ.get("FAKE_FOUND", "").split(os.environ.get("FAKE_FOUND_SEP", "|")) if x)
if os.environ.get("FAKE_ASK") and "answered" not in prompt:
    print(json.dumps({"result": "need a call\n" + found + os.environ["FAKE_ASK"] + "\nRESULT: asking",
                      "session_id": "s-1", "total_cost_usd": 0.01}))
    sys.exit()
if os.environ.get("FAKE_SILENT") and not resume:  # T-414: the turn ends, then claude -p exits 0 with empty stdout
    if os.environ["FAKE_SILENT"] == "transcript":  # its transcript, at the --session-id path, holds the last message
        sid = sys.argv[sys.argv.index("--session-id") + 1]
        d = os.path.join(os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude"), "projects", re.sub(r"[^A-Za-z0-9]", "-", os.getcwd()))
        os.makedirs(d, exist_ok=True)
        rows = [{"type": "assistant", "message": {"id": "m1", "content": [{"type": "text", "text": "starting"}]}},
                {"type": "assistant", "isSidechain": True, "message": {"id": "m2", "content": [{"type": "text", "text": "RESULT: blocked — a subagent"}]}},
                {"type": "assistant", "message": {"id": "m3", "content": [{"type": "text", "text": "did it"}]}},
                {"type": "assistant", "message": {"id": "m3", "content": [{"type": "text", "text": "RESULT: done"}]}},
                {"type": "cost-state", "startTime": 1, "totalCostUSD": 0.25}]
        with open(os.path.join(d, sid + ".jsonl"), "w") as f:
            f.writelines(json.dumps(r) + "\n" for r in rows)
    sys.exit()
print(json.dumps({"result": "did it\n" + found + evidence + os.environ.get("FAKE_RESULT_" + tier, os.environ.get("FAKE_RESULT", "RESULT: done")), "session_id": "s-1", "total_cost_usd": 0.01}))
''', r'''{"type": "system", "subtype": "init"}
{"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "unifiedWindows": {"five_hour": {"utilization": 0.1, "resetsAt": $five, "status": "allowed"}, "seven_day": {"utilization": 0.1, "resetsAt": $seven}}}}
{"type": "result", "result": "ok", "total_cost_usd": 0}''', python_if_set=(
    "FAKE_PROBES", "FAKE_PROBE_LIMIT", "FAKE_WINDOW_STEP", "FAKE_FIVE_HOUR", "FAKE_SEVEN_DAY", "FAKE_RESETS_0"))
# T-858's model lookup, in every fake `claude`: answer the initialize control request, as Claude Code
# does, with claude-<family>-5-5 for each family, and do nothing else.
FAKE_LOOKUP = r'''if "--input-format" in sys.argv and "--agent" not in sys.argv:
    for _line in sys.stdin:
        if json.loads(_line).get("request_id") == "initialize":
            _models = [{"value": name, "resolvedModel": f"claude-{name}-5-5",
                        "supportedEffortLevels": ["low", "medium", "high", "xhigh", "max"]}
                       for name in ("opus", "sonnet", "haiku", "fable")]
            print(json.dumps({"type": "control_response", "response": {
                "subtype": "success", "request_id": "initialize", "response": {"models": _models}}}))
    sys.exit()
'''
FAKE_CLAUDE = FAKE_CLAUDE.replace("#LOOKUP\n", FAKE_LOOKUP)


# T-400: dispatch reads the battery (pmset) and holds the device awake (caffeinate) through whatever is on
# PATH, so every test runs with these fakes first on it: the suite never reads the real battery (a
# discharging laptop under 20% would pause every dispatch) nor holds the real device awake. FAKE_BATTERY
# names a file holding "<percent> <discharging|charging>" (no file: on AC, 100%); FAKE_WAKE_LOG, a file
# the fake keep-awake appends "up <pid>" and "down <pid>" to. The fake keep-awake ends, as the real one
# does, when the pid it was given (caffeinate -w N, or tail's --pid=N) is gone.
# T-418: the same for the lid poll: fake ioreg prints AppleClamshellState from a FAKE_LID file
# ("closed", anything else is open; no file: open), fake system_profiler prints a FAKE_DISPLAYS file
# verbatim (no file: the built-in panel only), and `pmset displaysleepnow` appends "dim" to FAKE_DIM_LOG.
# T-903: pmset and ioreg are sh (FAKE_SH), as every scan of a dispatch runs them.
FAKE_PMSET = f'#!{FAKE_SH}' + r'''
if [ "$*" = displaysleepnow ]; then
  if [ -n "$FAKE_DIM_LOG" ]; then echo dim >> "$FAKE_DIM_LOG"; fi
  exit
fi
pct=100 state=charged src='AC Power'
if [ -n "$FAKE_BATTERY" ] && [ -e "$FAKE_BATTERY" ]; then
  read -r pct state < "$FAKE_BATTERY"
  if [ -z "$state" ]; then echo "fake pmset: $FAKE_BATTERY needs <percent> <state>" >&2; exit 1; fi
fi
if [ "$state" = discharging ]; then src='Battery Power'; fi
printf "Now drawing from '%s'\n -InternalBattery-0 (id=1)\t%s%%; %s; 3:00 remaining present: true\n" "$src" "$pct" "$state"
'''


FAKE_IOREG = f'#!{FAKE_SH}' + r'''
lid= shut=No
if [ -n "$FAKE_LID" ] && [ -e "$FAKE_LID" ]; then read -r lid < "$FAKE_LID"; fi
if [ "$lid" = closed ]; then shut=Yes; fi
printf '+-o IOPMrootDomain\n    {\n      "AppleClamshellState" = %s\n    }\n' "$shut"
'''


FAKE_SYSPROF = r'''#!/usr/bin/env python3
import os
f = os.environ.get("FAKE_DISPLAYS")
print(open(f).read() if f and os.path.exists(f)
      else "Displays:\n    Color LCD:\n      Connection Type: Internal\n")
'''


FAKE_WAKE = r'''#!/usr/bin/env python3
import os, signal, sys, time
a = sys.argv[1:]
pid = int(a[a.index("-w") + 1]) if "-w" in a else int([x for x in a if x.startswith("--pid=")][0][6:])
log = os.environ.get("FAKE_WAKE_LOG")
def say(what):
    if log:
        with open(log, "a") as f:
            f.write(f"{what} {os.getpid()}\n")
def down(*_):
    say("down")
    sys.exit(0)
signal.signal(signal.SIGTERM, down)
say("up")
while True:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        down()
    except PermissionError:
        pass
    time.sleep(0.05)
'''


# T-917: the `claude` of a test that has no fake of its own. It answers the model lookup and fails on any other
# call, so no test process starts the real CLI for a lookup. A test's own fake goes before it on PATH.
FAKE_DEFAULT_CLAUDE = ("#!/usr/bin/env python3\nimport json, sys\n" + FAKE_LOOKUP
                       + 'sys.exit("the default fake claude only answers the model lookup")\n')


FAKE_DEVICE = Path(tempfile.mkdtemp(prefix="ergon-fake-device-"))


atexit.register(shutil.rmtree, FAKE_DEVICE, True)
for _name, _src in (("pmset", FAKE_PMSET), ("caffeinate", FAKE_WAKE), ("ioreg", FAKE_IOREG),
                    ("system_profiler", FAKE_SYSPROF), ("claude", FAKE_DEFAULT_CLAUDE)):
    (FAKE_DEVICE / _name).write_text(_src.replace("#!/usr/bin/env python3", FAKE_SHEBANG))
    (FAKE_DEVICE / _name).chmod(0o755)


os.environ["PATH"] = f"{FAKE_DEVICE}{os.pathsep}{os.environ.get('PATH', '')}"


# T-858: ergon asks each provider CLI for its models. The fake `claude` answers the initialize request
# with FAKE_CLAUDE_MODELS. In-process tests read these lists through fake_lookups(), or run the lookup against a
# fake on PATH: FAKE_DEFAULT_CLAUDE when the test has none of its own.
LEVELS = ["low", "medium", "high", "xhigh", "max"]
FAKE_CLAUDE_MODELS = [{"value": name, "resolvedModel": f"claude-{name}-5-5", "supportedEffortLevels": LEVELS}
                      for name in ("opus", "sonnet", "haiku", "fable")]
FAKE_CODEX_MODELS = {"sol": ("gpt-6.2-sol", (*LEVELS, "ultra")), "terra": ("gpt-6.1-terra", (*LEVELS, "ultra")),
                     "luna": ("gpt-6-luna", tuple(LEVELS))}


# The same Codex list for a fake `codex`: put this right after its `import json, sys` line.
FAKE_CODEX_LOOKUP = f'''if sys.argv[1:] == ["debug", "models"]:
    print({json.dumps({"models": [
        {"slug": slug, "visibility": "list", "supported_reasoning_levels": [{"effort": e} for e in levels]}
        for slug, levels in FAKE_CODEX_MODELS.values()]})!r})
    sys.exit()
'''


def _real_lookups():
    from ergon import runner
    return {"claude": runner._claude_models, "codex": runner._codex_models}


# Read when this module loads, before any test patches them: each test module imports this one first.
REAL_LOOKUPS = _real_lookups()


def fake_lookups(test, claude=None, codex=None):
    """Patch runner's model lookups for one test and clear the kept lookups."""
    from unittest import mock
    from ergon import runner
    if claude is None:
        claude = {}
        for m in FAKE_CLAUDE_MODELS:
            claude[m["value"]] = claude[m["resolvedModel"]] = (m["resolvedModel"], tuple(m["supportedEffortLevels"]))
    codex = codex or {**FAKE_CODEX_MODELS, **{slug: (slug, levels) for slug, levels in FAKE_CODEX_MODELS.values()}}
    for patcher in (mock.patch.dict(runner.LOOKUPS, clear=True),
                    mock.patch.object(runner, "_claude_models", lambda: dict(claude)),
                    mock.patch.object(runner, "_codex_models", lambda: dict(codex))):
        patcher.start()
        test.addCleanup(patcher.stop)


GIT = shutil.which("git")


def sh(*cmd, cwd, check=True, env=None, inp=None):
    # no input: never the terminal the tests run in, where `ergon new epic` would stop to ask
    kw = {"stdin": subprocess.DEVNULL} if inp is None else {"input": inp}
    run = cmd
    if cmd[0] == "git" and env is None and GIT:
        # T-903: Python uses posix_spawn, a quarter less CPU per git call than its fork, only for a full path, no
        # cwd and close_fds=False. Python's own files are never inherited, so nothing leaks into git. A test
        # that passes `env` may have its own git on PATH, so that call is left alone.
        run = (GIT, "-C", str(cwd), *cmd[1:])
        kw["close_fds"] = False
    else:
        kw["cwd"] = cwd
    r = subprocess.run(run, capture_output=True, text=True, env=env, **kw)
    if check and r.returncode:
        raise AssertionError(f"{cmd} failed ({r.returncode}):\n{r.stdout}\n{r.stderr}")
    return r


def cli(*args, cwd, check=True, env=None, inp=None):
    """`sh(sys.executable, ERGON, *args, ...)`, run in a fork of a process that has already imported ergon
    (tests/forkcli.py, T-408): the same CLI code, argv, cwd, environment and stdio, without the interpreter
    start and the imports that were most of the suite's time."""
    r = forkcli.run(args, cwd=cwd, env=env, inp=inp)
    if check and r.returncode:
        raise AssertionError(f"{r.args} failed ({r.returncode}):\n{r.stdout}\n{r.stderr}")
    return r


def fake_claude(script):
    """Give fake helper CLIs both subscription windows for the runner's probes, and the model lookup."""
    shebang, _, body = script.partition("\n")
    return probe_first(shebang + "\nimport json, sys\n" + FAKE_LOOKUP + body, '''\
{"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": {"five_hour": {"utilization": 0.1, "resetsAt": $five}, "seven_day": {"utilization": 0.1, "resetsAt": $seven}}}}
{"type": "result", "result": "ok", "total_cost_usd": 0}''')


def clean_env(**extra):
    # ERGON_MAIN_CHECKOUT (config.MAIN_CHECKOUT_ENV): a dispatched worker running this suite has it, naming
    # its own project; left in, an agent-shell set/new in a test's project would read that one (T-490).
    # ERGON_WORKTREE (gates.WORKTREE_ENV) is dropped for the same reason: it names the worker's own worktree.
    env = {k: v for k, v in os.environ.items()
           if k not in ("CLAUDECODE", "AI_AGENT", "CLAUDE_PROJECT_DIR", "ERGON_MAIN_CHECKOUT", "ERGON_WORKTREE")}
    env.update(GIT_AUTHOR_NAME="Tester", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="Tester", GIT_COMMITTER_EMAIL="t@example.com")
    env.update(extra)
    return env


def next_second():
    """Wait until the clock's whole second turns over (T-417), so what a command names to the second from now on
    (run logs) gets a later name than what any command named before this call. A fixed 1.1s sleep did the same in
    twice the time on average."""
    time.sleep(1.01 - time.time() % 1)


def today():
    """The local date, as ergon stamps it."""
    return time.strftime("%Y-%m-%d")


def stamped(template, since):
    """`template` with `{day}` filled in by each day from `since` (read before the command ran) to
    now: one string, or two when the run crossed midnight. Check a date a command stamped against
    these, never against the clock read a second time (T-313)."""
    return [template.replace("{day}", d) for d in dict.fromkeys((since, today()))]


_clonefile = getattr(ctypes.CDLL(None), "clonefile", None) if sys.platform == "darwin" else None


def copy_tree(src, dst):
    """Copy the folder `src` to `dst`, which must not exist (its parent must), with symlinks kept as symlinks.
    On macOS it asks APFS for a clone of the whole tree (T-903): one call and about 1 ms of CPU, where
    shutil.copytree takes 27 ms for a 72-file project. Invariant: a clone is a copy, never a link. The two share
    disk blocks only until either is written, so no test sees another's writes. Where a clone can't be made
    (another system, another volume), copytree makes the copy."""
    if _clonefile is None or _clonefile(os.fsencode(src), os.fsencode(dst), 0):
        shutil.copytree(src, dst, symlinks=True)


def refresh_index(*repos):
    """Put a copied checkout's new inodes and ctimes in git's index, so git sees a clean tree (T-408)."""
    for repo in repos:
        sh("git", "update-index", "-q", "--refresh", cwd=repo)


def own_file(name, old):
    """This repo's own `.ergon/<name>`. It is at the path `old` until a human moves this repo (T-920)."""
    new = ERGON.parent / ".ergon" / name
    return new if new.exists() else ERGON.parent / old


def own_map():
    return own_file("concepts.toml", "concepts.toml")


def write_config(root, text):
    """Write a project's config. A repo that ergon has not set up yet has no .ergon/ folder."""
    path = root / ".ergon" / "config.toml"
    path.parent.mkdir(exist_ok=True)
    path.write_text(text)
    return path


def git_init(path):
    """A repo at `path` with one commit, "init", of a README.md. A new folder gets a copy of one repo built once per
    process (T-903), as building it takes six git calls. A folder that exists is built in place: its files are in
    the commit too. Invariant: a new repo holds no absolute path."""
    if not path.exists():
        if "init" not in _TEMPLATES:
            _TEMPLATES["init"] = Path(tempfile.mkdtemp(prefix="ergon-init-", dir=_TEMPLATE_DIR)) / "repo"
            _TEMPLATES["init"].mkdir()  # not the mkdtemp folder itself: a copy would keep its mode, 0700
            git_init(_TEMPLATES["init"])
        path.parent.mkdir(parents=True, exist_ok=True)
        copy_tree(_TEMPLATES["init"], path)
        return refresh_index(path)
    sh("git", "init", "-q", "-b", "main", cwd=path)
    sh("git", "config", "user.name", "Tester", cwd=path)
    sh("git", "config", "user.email", "t@example.com", cwd=path)
    (path / "README.md").write_text("hi\n")
    sh("git", "add", "-A", cwd=path)
    sh("git", "commit", "-qm", "init", cwd=path)


def hist_row(path, **row):
    """Append a history row for the task file `path`, as the command a human would have run does (T-425:
    `check` compares hand-written stamps and endings against history). No row if the task has no history."""
    hist = next((p / "runs" / "history.jsonl" for p in path.parents if (p / "runs").is_dir()), None)
    tid = re.match(r"T-\d+", path.name)
    if hist and tid and hist.exists() and f'"task": "{tid[0]}"' in hist.read_text():
        with open(hist, "a") as h:
            h.write(json.dumps({"at": "2026-01-01T00:00:00+00:00", "task": tid[0], "epic": None, "by": "Tester",
                                "hand": True, **row}) + "\n")


def stamp(path, record=True):
    """What a human does by hand: status ready + an approved: stamp. `record`: also the `approved` row."""
    text = path.read_text()
    text = re.sub(r"^status: proposed$", "status: ready", text, flags=re.M)
    text = re.sub(r"^approved:.*$", "approved: Tester 2026-01-01", text, flags=re.M)
    # Atomic (temp file + os.replace): a running `--watch` dispatch must never read the file
    # truncated, or it sees "missing frontmatter" and skips the task for good (T-605, T-607).
    tmp = path.with_name(path.name + ".stamp.tmp")
    tmp.write_text(text)
    os.replace(tmp, path)
    if record:
        hist_row(path, event="approved")


def end(path, status):
    """Close a task file by hand, with the `status` row `ergon set` or `close` would have left."""
    text = path.read_text()
    old = re.search(r"^status: (\w+)$", text, flags=re.M)[1]
    path.write_text(re.sub(r"^status: \w+$", f"status: {status}", text, count=1, flags=re.M))
    hist_row(path, event="status", **{"from": old, "to": status})


_TEMPLATES = {}  # (config, journal, prep) -> the freshly set-up project Project.setUp copies; "init" -> git_init's


_TEMPLATE_DIR = tempfile.mkdtemp(prefix="ergon-templates-")
atexit.register(shutil.rmtree, _TEMPLATE_DIR, True)


class Project(unittest.TestCase):
    config = ""
    journal = False  # finishing an epic would run `claude -p` for its journal entry; only tests of that turn it on
    prep = False  # dispatch runs prep (claude -p) on stale proposed work (T-328); only tests of that turn it on

    def setUp(self):
        fake_lookups(self)
        self.since = today()  # what the test's commands stamp is this day or a later one: see stamped()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve() / "proj"
        self.env = clean_env()
        # T-408: the project every test starts from is built once per process for each (config, journal,
        # prep) and copied, as building it took 7 git calls and an `ergon init` per test. A copy is the same
        # project: `ergon init` writes no absolute path (only .ergon/config.toml and .gitignore, checked when this
        # was written), and refresh_index makes git see a clean tree whether or not a command refreshes the
        # index itself.
        copy_tree(self.template(), self.root)
        refresh_index(*(self.root / repo for repo in self.template_repos))

    template_repos = (".",)  # every git checkout in the template, relative to root: each copy refreshes its index

    def template_key(self):
        """What the template is built from: two tests whose keys match start from the same project."""
        return (self.config, self.journal, self.prep)

    def build_template(self, root):
        """The setup a subclass bakes into its template (T-417), run once per process for each key; a subclass
        that overrides this adds whatever it reads to template_key and each git checkout it makes to
        template_repos, and the setup must write no absolute path and nothing from the test (its tmp folder,
        env or clock beyond commit times), as a copy keeps it."""

    def template(self):
        key = (type(self).build_template, self.template_key())
        if key not in _TEMPLATES:
            root = Path(tempfile.mkdtemp(prefix="ergon-template-", dir=_TEMPLATE_DIR)) / "proj"
            git_init(root)
            self.ergon("init", "--unsigned", cwd=root)  # T-426: a new config is signed by default
            # T-862: the template lists both providers. Most tests run on one fake CLI, so drop the line.
            cfg = root / ".ergon/config.toml"
            cfg.write_text("".join(l for l in cfg.read_text().splitlines(True) if not l.startswith("providers = ")))
            if self.config:
                (root / ".ergon/config.toml").write_text(textwrap.dedent(self.config))
            if not self.journal:
                cfg = root / ".ergon/config.toml"
                cfg.write_text("journal = false\n" + cfg.read_text())
            if not self.prep:
                cfg = root / ".ergon/config.toml"
                cfg.write_text("prep = []\n" + cfg.read_text())
            sh("git", "add", "-A", cwd=root)
            sh("git", "commit", "-qm", "ergon", cwd=root)
            self.build_template(root)
            _TEMPLATES[key] = root
        return _TEMPLATES[key]

    def tearDown(self):
        self.tmp.cleanup()

    def ergon(self, *args, cwd=None, check=True, env=None, inp=None):
        return cli(*args, cwd=cwd or self.root, check=check, env=env or self.env, inp=inp)

    def task_file(self, tid):
        hits = list((self.root / ".ergon/tasks").rglob(f"{tid}-*.md"))
        self.assertEqual(len(hits), 1, hits)
        return hits[0]

    def status(self, tid):
        # T-347: ergon rewrites a task file in place (truncate, then write), and a dispatch running beside
        # the test (--watch) can be partway through that, or through moving the file, when this reads it:
        # an empty or half-written file has no status line yet, so read again for a moment before failing
        deadline = time.time() + 5
        while True:
            hits = list((self.root / ".ergon/tasks").rglob(f"{tid}-*.md"))
            try:
                m = re.search(r"^status: (\w+)", hits[0].read_text(), re.M) if len(hits) == 1 else None
            except FileNotFoundError:
                m = None
            if m or time.time() > deadline:
                break
            time.sleep(0.05)
        self.assertIsNotNone(m, f"{tid}: no single task file with a status line: {hits}")
        return m.group(1)

    def guard(self, tool, tool_input, *extra, env=None, cwd=None):
        event = json.dumps({"tool_name": tool, "tool_input": tool_input, "cwd": str(cwd or self.root)})
        out = self.ergon("hook", "guard", *extra, inp=event, env=env).stdout
        return json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"] if out.strip() else None


def approve_epic(test, eid="E-001"):
    """What a human does: approve the epic's brief from their own terminal, which opens it."""
    r = test.ergon("approve", eid, env=clean_env(ERGON_ASK_STDIN="1"), inp="y\n")
    test.assertIn("approved 1", r.stdout)
    return r


FAKE_EPIC_CLAUDE = r"""#!PYTHON
'''Stands in for `claude -p` under `ergon new epic`. Logs what it was told per call to $EPIC_TMP/calls.
Judges an answer concrete when it contains $EPIC_OK, and otherwise follows up on its words. Every
reply has more suggestions than may be shown, one of them ranked. $EPIC_RAW replies that instead;
$EPIC_EXIT exits with that status.'''
import json, os, sys
prompt = sys.stdin.read()
known = json.loads(next(l for l in prompt.splitlines() if l.startswith("{")))
with open(os.path.join(os.environ["EPIC_TMP"], "calls"), "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "known": known, "cwd": os.listdir(".")}) + "\n")
if os.environ.get("EPIC_EXIT"):
    sys.exit(int(os.environ["EPIC_EXIT"]))
about = known.get("answer", known["epic"])
reply = {"concrete": os.environ.get("EPIC_OK", "\0") in about, "question": f"Who needs {about}?",
         "suggestions": [f"{n} {about} for people \x1b[31mwho wait" for n in ("Zulu", "Yankee")]
         + [f"Alpha {about} (Recommended)", "Nothing to do with it at all", 7]
         + [f"{n} {about} for people who wait" for n in ("Mike", "Lima", "Kilo")]}
if "answer" not in known:
    del reply["concrete"], reply["question"]
print(json.dumps({"type": "result", "is_error": False, "total_cost_usd": 0.001,
                  "result": os.environ.get("EPIC_RAW") or "Here:\n```json\n" + json.dumps(reply) + "\n```"}))
"""


FAKE_GH = r"""#!/usr/bin/env python3
import json, os, sys
with open(os.environ["FAKE_GH_LOG"], "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\n")
if sys.argv[1:3] != ["issue", "view"]:
    sys.exit("fake gh: only issue view")
num = int(sys.argv[3])
if num == 404:
    sys.exit("GraphQL: Could not resolve to an issue")
print(json.dumps({"number": num, "title": f"Widget #{num} crashes on save", "state": "OPEN",
                  "url": f"https://github.com/acme/app/issues/{num}", "labels": [{"name": "bug"}],
                  "body": "Steps:\n## Repro\nclick save"}))
"""


class DispatchProject(Project):
    """A project with a companion checkout, worker rules and the fake `claude` on PATH."""
    config = '''
        trunk = "main"
        worker_rules = ".ergon/WORKER.md"

        [[companion]]
        name = "acme/public"
        path = "pub/src"
        trunk = "main"
        forbid_tracker_ids = true
    '''
    diagnose = False  # dispatch diagnoses each block (claude -p, T-337); only tests of that turn it on
    template_repos = (".", "pub/src")

    def template_key(self):
        return super().template_key() + (self.diagnose,)

    def build_template(self, root):
        # T-417: built once per process, in the template, as it was 7 git calls per test (the companion's
        # git_init and the setup commit); every test still starts from this same project
        if not self.diagnose:
            cfg = root / ".ergon/config.toml"
            cfg.write_text("diagnose = false\n" + cfg.read_text())
        git_init(root / "pub" / "src")
        with open(root / ".gitignore", "a") as f:
            f.write("pub/\n")
        (root / ".ergon/WORKER.md").write_text("Never touch prod.\n")
        sh("git", "add", "-A", cwd=root)
        sh("git", "commit", "-qm", "setup", cwd=root)

    def setUp(self):
        super().setUp()
        bindir = Path(self.tmp.name) / "bin"
        bindir.mkdir()
        (bindir / "claude").write_text(FAKE_CLAUDE)
        (bindir / "claude").chmod(0o755)
        self.env = clean_env(PATH=f"{bindir}:{os.environ['PATH']}")
        self.env["FAKE_WINDOW_COUNT"] = str(Path(self.tmp.name) / "window-count")


@functools.cache
def has_repro_sandbox():
    """Does this platform have the sandbox a reviewer's REPRO runs under (T-391), and does it start
    here? T-464: inside a dispatched worker's own sandbox (Claude Code's sandboxed Bash) it is on the
    path but can't start, as a seatbelt profile can't nest; the dispatcher's gates, which run
    outside that sandbox, still run these tests."""
    cmd = (["sandbox-exec", "-p", "(version 1)(allow default)", "true"] if sys.platform == "darwin"
           else ["bwrap", "--ro-bind", "/", "/", "true"] if sys.platform.startswith("linux") else None)
    if not cmd or not shutil.which(cmd[0]):
        return False
    return subprocess.run(cmd, capture_output=True).returncode == 0


@functools.cache
def has_pty():
    """Can this process open a pseudo-terminal? T-464: a dispatched worker's sandboxed Bash can't (its
    seatbelt profile refuses it), so the tests that play a human at a terminal skip there; the
    dispatcher's gates run them. T-487: openpty() alone wasn't enough: in a worker's sandbox it
    worked, yet the pty tests' fork/exec/reap path failed on os.waitpid. So probe what the tests do:
    pty.fork() a child that exits at once, reap it (time-bounded, killed on timeout), close the fd.
    Cached: the probe runs once per process."""
    import pty
    pid = fd = None
    try:
        pid, fd = pty.fork()
        if pid == 0:
            try:  # T-761: the Codex worker sandbox allows a pty but refuses /dev/tty, which gates.ask opens
                open("/dev/tty", "r").close()
                open("/dev/tty", "w").close()
            except OSError:
                os._exit(1)
            os._exit(0)
        deadline = time.monotonic() + 5
        while True:
            done, status = os.waitpid(pid, os.WNOHANG)
            if done:
                pid = None
                return os.waitstatus_to_exitcode(status) == 0
            if time.monotonic() > deadline:
                return False
            time.sleep(0.01)
    except OSError:  # includes ChildProcessError
        pid = None
        return False
    finally:
        # The master closes before the reap: a child stuck flushing to the pty in exit() ignores
        # SIGKILL until then (T-610). The reap polls with a deadline, so it can't block forever.
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if pid:
            try:
                os.kill(pid, 9)
                deadline = time.monotonic() + 5
                while not os.waitpid(pid, os.WNOHANG)[0] and time.monotonic() < deadline:
                    time.sleep(0.01)
            except OSError:
                pass


BREAKDOWN_REPLY = """Read the code.

TASK: Add the schema
tier: haiku
tier_why: the exact change is written below
category: chore
touches: db/schema.sql
depends:
## What
Add a `widgets` table to db/schema.sql:1.
## Done when
- `widgets` is in db/schema.sql
END TASK

**TASK: Read widgets in the API**
tier: sonnet
tier_why: one subsystem, has to run its tests
category: chore
touches: api/widgets.py
depends: 1
## What
Serve the table from api/widgets.py.
## Done when
- GET /widgets returns the rows
## Notes
Keep it small.
END TASK

TASK: Sign widget exports
tier: opus
tier_why: signing
category: feature
touches: server/auth/sign.py, api/export.py
depends: 1, 2
## What
Sign each export.
## Done when
- exports verify
## Options
Crux: where the signing key lives
- durable: sign with a per-export key
  Optimizes for: blast radius per key
  Gives up: more keys to store
  Regret if: key storage turns out costly
- minimal: sign with the account key
  Optimizes for: the fewest moving parts
  Gives up: one key signs everything
  Regret if: the account key leaks
END TASK

TASK: Rotate the signing key
tier: sonnet
tier_why: it looks small
category: chore
touches: server/auth/keys.py
depends:
## What
Rotate it.
## Done when
- rotated
END TASK

TASK: Announce the rotation
tier: haiku
tier_why: a doc row
category: chore
touches: docs/keys.md
depends: 4
## What
Say so in docs/keys.md.
## Done when
- the row is there
END TASK

TASK: Something vague
tier: sonnet
tier_why: unsure
touches: api/x.py
depends:
## What
Make it better.
## Done when
END TASK

TASK: Guess the owner
tier: sonnet
tier_why: easy
owner: someone
touches: api/y.py
depends:
## What
x
## Done when
- y
END TASK

TASK: Cut off mid-block
tier: haiku
tier_why: truncated
touches: a.md
depends:
## What
half

RESULT: done
"""


LENS_OPTIONS = """## Options
Crux: how much to build now
- minimal: do the smallest change that works
  Optimizes for: speed of landing
  Gives up: reuse later
  Regret if: a second caller shows up
- durable: build a shared helper for every caller
  Optimizes for: reuse by later work
  Gives up: a bigger diff to review
  Regret if: nothing else ever calls it
"""


DIAGNOSE_FIX = """Read the log.
DIAGNOSIS: tests/test_db.py:12 opens a socket to a database the sandbox doesn't have
NEXT: fix
TASK: Run the db tests against sqlite in memory
tier: sonnet
tier_why: one test module and its fixture
category: bugfix
touches: tests/test_db.py
depends:
## What
Point the fixture at tests/test_db.py:12 to sqlite in memory.
## Done when
- the db tests pass with no database server
END TASK
"""


DIAGNOSE_OPTIONS = """## Options
Crux: whether the tests need a real server
- minimal: sqlite in memory
  Optimizes for: no server
  Gives up: postgres-only behaviour
  Regret if: a bug only postgres shows
- defer: keep the server
  Optimizes for: nothing changes
  Gives up: the sandbox can't run them
  Regret if: it blocks again
"""


def history(root):
    """Every row of <state>/runs/history.jsonl. Fails the test on a line that isn't one JSON object."""
    path = root / ".ergon/tasks" / "runs" / "history.jsonl"
    rows = []
    for n, line in enumerate(path.read_text().splitlines(), 1) if path.exists() else ():
        row = json.loads(line)  # raises on a torn or interleaved line
        if row.get("hand"):  # a row hist_row() wrote for a stamp or ending made by hand (T-425), not an event
            continue
        assert isinstance(row, dict) and {"at", "task", "epic", "event"} <= row.keys(), (n, line)
        rows.append(row)
    return rows


def check_incident(test, row, layer, reason):
    """An incident row names a patch that applies cleanly to its `base` and a JSON record of it."""
    test.assertEqual((row["event"], row["layer"]), ("incident", layer))
    meta = json.loads((test.root / row["meta"]).read_text())
    patch = test.root / row["patch"]
    test.assertEqual(meta["task"], row["task"])
    test.assertEqual(meta["layer"], layer)
    test.assertIn(reason, meta["reason"])
    test.assertTrue(set(meta) >= {"log", "base", "tip", "tier"}, meta)
    for sha in (meta["base"], meta["tip"]):  # both commits outlive the branch
        test.assertEqual(subprocess.run(["git", "-C", str(test.root), "cat-file", "-e", sha]).returncode, 0)
    test.assertTrue(patch.read_text().strip())
    with tempfile.TemporaryDirectory() as d:  # a clean checkout of `base` takes the patch
        subprocess.run(["git", "-C", str(test.root), "worktree", "add", "--detach", d, meta["base"]],
                       check=True, capture_output=True)
        try:
            r = subprocess.run(["git", "-C", d, "apply", "--check", str(patch)], capture_output=True, text=True)
            test.assertEqual(r.returncode, 0, r.stderr)
        finally:
            subprocess.run(["git", "-C", str(test.root), "worktree", "remove", "--force", d], capture_output=True)


def events(root, tid):
    """tid's steps. A window_call row names its task too (T-820), but it holds one call's window readings."""
    return [r["event"] for r in history(root) if r["task"] == tid and r["event"] != "window_call"]


def window_call(points, provider="claude", model="claude-sonnet-5-5", kind=None, item=None, started=None):
    """Record the two window_call rows that budget.reserve writes for one finished call (T-820), as
    this process. The kind and the task or epic come from budget.tag() when one is active, as there.
    Configure the project first: history.record writes to its state directory."""
    import os
    import time
    import uuid
    from ergon import budget, history as H
    tagged = budget.call_for.get() or {}
    kind, item = tagged.get("kind") or kind or "helper", tagged.get("item") if item is None else item
    now = time.time() if started is None else started
    fields = dict(call=uuid.uuid4().hex, provider=provider, kind=kind, started=now, model=model)
    H.record("window_call", item, **fields, pid=os.getpid(), deadline=now + 600, before={}, points={})
    H.record("window_call", item, **fields, ended=now + 1, before={}, after={}, points=points, unmeasured=[])


ARGV_LOG_CLAUDE = r"""#!PYTHON
'''Logs every `claude` call (argv and the start of stdin) to $ARGV_LOG, then runs the fake claude
next to it with the same arguments and input, and relays what it prints.'''
import json, os, subprocess, sys
data = sys.stdin.read()  # the test gives dispatch /dev/null, so a call with no input reads ""
with open(os.environ["ARGV_LOG"], "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "stdin": data[:400]}) + "\n")
r = subprocess.run([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "claude-fake")]
                   + sys.argv[1:], input=data, capture_output=True, text=True)
sys.stdout.write(r.stdout)
sys.stderr.write(r.stderr)
sys.exit(r.returncode)
"""


FAKE_GRADE_CLAUDE = r'''#!PYTHON
"""Stands in for `claude -p` under `ergon grade`. Answers every pair the prompt lists by
$GRADE_RANK (comma-separated, earlier wins; IDs in $GRADE_TIES tie everything, IDs in $GRADE_SKIP
get no row), then merges in the JSON in $GRADE_EXTRA (top-level keys, extra rows, extra why). With
$GRADE_RAW the reply is that text instead. Saves its prompt and argv in $GRADE_TMP."""
import json, os, re, sys
tmp = os.environ["GRADE_TMP"]
prompt = sys.stdin.read()
open(os.path.join(tmp, "grade-prompt.txt"), "w").write(prompt)
open(os.path.join(tmp, "grade-argv.json"), "w").write(json.dumps(sys.argv[1:]))
if os.environ.get("GRADE_RAW"):
    print(json.dumps({"type": "result", "is_error": False, "total_cost_usd": 0.03, "result": os.environ["GRADE_RAW"]}))
    sys.exit()
rank = os.environ.get("GRADE_RANK", "").split(",")
ties = set(os.environ.get("GRADE_TIES", "").split(","))
skip = set(os.environ.get("GRADE_SKIP", "").split(","))
pairs, ids = [], set()
for a, b in re.findall(r"^(T-\d+) vs (T-\d+)$", prompt.split("Pairs (a vs b):")[1], re.M):
    ids |= {a, b}
    if a in skip or b in skip:
        continue
    w = "tie" if a in ties or b in ties else ("a" if rank.index(a) < rank.index(b) else "b")
    pairs.append({"a": a, "b": b, "winner": w})
reply = {"pairs": pairs, "why": {i: f"why {i}" for i in sorted(ids)}}
extra = json.loads(os.environ.get("GRADE_EXTRA", "{}"))
reply["pairs"] += extra.pop("pairs", [])
reply["why"].update(extra.pop("why", {}))
reply.update(extra)
print(json.dumps({"type": "result", "is_error": False, "total_cost_usd": 0.03,
                  "result": "Here:\n```json\n" + json.dumps(reply) + "\n```"}))
'''


def grade_bin(tmp):
    bindir = Path(tmp) / "bin"
    bindir.mkdir()
    (bindir / "claude").write_text(fake_claude(FAKE_GRADE_CLAUDE.replace("#!PYTHON", f"#!{sys.executable}")))
    (bindir / "claude").chmod(0o755)
    return f"{bindir}:{os.environ['PATH']}"


def without_grade(text):
    return re.sub(r"^(cod|cod_why|graded):.*\n", "", text, flags=re.M)


FAKE_LEARN_CLAUDE = r'''#!PYTHON
"""Stands in for `claude -p` under `ergon learn`. Replies with the text in $LEARN_REPLY (the
classes JSON; default an empty classes list) after a line of prose. Appends its prompt to
$LEARN_TMP/learn-prompts.jsonl and writes its argv to $LEARN_TMP/learn-argv.json."""
import json, os, sys
tmp = os.environ["LEARN_TMP"]
prompt = sys.stdin.read()
with open(os.path.join(tmp, "learn-prompts.jsonl"), "a") as f:
    f.write(json.dumps(prompt) + "\n")
open(os.path.join(tmp, "learn-argv.json"), "w").write(json.dumps(sys.argv[1:]))
reply = os.environ.get("LEARN_REPLY", '{"classes": []}')
print(json.dumps({"type": "result", "is_error": False, "total_cost_usd": 0.04,
                  "result": "Here are the classes:\n" + reply}))
'''


PREP_MAP = """\
[[concern]]
id = "visibility"

[[concern]]
id = "model"

[[component]]
id = "ui.serve"
concern = "visibility"
files = ["ergon/serve.py"]
terms = ["board"]

[[component]]
id = "model.tasks"
concern = "model"
files = ["ergon/tasks.py"]
terms = ["task"]
"""


class PrepProject(Project):
    """A project with a concept map, four proposed tasks (two touching a visible part) and an
    epic, with grade.call stood in for by a well-formed reply for each prep step."""
    config = 'concepts = ".ergon/concepts.toml"\n'
    prep = True

    def setUp(self):
        super().setUp()
        (self.root / ".ergon/concepts.toml").write_text(PREP_MAP)
        sh("git", "add", "-A", cwd=self.root)
        sh("git", "commit", "-qm", "map", cwd=self.root)
        for title, touches in (("Board column", "ergon/serve.py"), ("Task model", "ergon/tasks.py"),
                               ("Board badge", "ergon/serve.py"), ("Parse dates", "ergon/tasks.py")):
            self.ergon("new", "task", title, "--tier", "sonnet", "--touches", touches)
        self.ergon("new", "epic", "Make it faster")
        from ergon import config as _config
        _config.configure(self.root)
        self.calls = []

    def fake(self, text, model, budget, who="grade", **kw):
        """Stands in for grade.call: a well-formed reply for each step, naming what it was asked."""
        ids = list(dict.fromkeys(re.findall(r"<<<brief (T-\d+) ", text) + re.findall(r"^=== (T-\d+) ===$", text, re.M)))
        self.calls.append((who, ids))
        if who == "grade":
            pairs = re.findall(r"^(T-\d+) vs (T-\d+)$", text, re.M)
            reply = {"pairs": [{"a": a, "b": b, "winner": "a"} for a, b in pairs], "why": {}}
        elif who == "fill":
            reply = {"tasks": {i: {"what": "It does x.", "done_when": ["y holds"], "touches": ["ergon/x.py"],
                                   "tier": "sonnet", "tier_why": "one module", "category": "chore", "effort": "medium"} for i in ids}}
        elif who == "tag":
            reply = {"tasks": {i: ["model.tasks"] for i in ids}}
        elif who == "quiz":
            reply = [{"task": i, "question": "What changes?", "options": ["a", "b", "c"], "answer": 0,
                      "explanation": "the brief says a"} for i in ids]
        elif who == "restate":
            reply = [{"task": i, "text": "A user sees x; nothing else changes."} for i in ids]
        elif who == "mock":
            reply = {"where": "/review", "nodes": [{"type": "text", "text": "a column"}]}
        else:  # arch
            reply = {"change": False}
        return {"result": json.dumps(reply), "total_cost_usd": 0.25}

    @staticmethod
    def broken(text, model, budget, who="grade", **kw):
        raise SystemExit(f"ergon {who}: claude failed (rate limited); nothing written")

    def patched(self, fn=None):
        from unittest import mock
        from ergon import grade as _grade
        return mock.patch.object(_grade, "call", fn or self.fake)

    def edit(self, tid):
        f = self.task_file(tid)
        f.write_text(f.read_text().replace("## What\n", "## What\nOne more line of brief.\n", 1))

    def quiet(self, fn, *a, **kw):
        import contextlib
        import io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            got = fn(*a, **kw)
        return got, out.getvalue()

    def check_shape(self, info):
        self.assertTrue({"ran", "wrote", "cost", "warning"} <= set(info), info)


def dispatch_json(root):
    """<state>/runs/dispatch/status.json as dispatch last wrote it, or None (T-330)."""
    f = Path(root) / ".ergon/tasks" / "runs" / "dispatch" / "status.json"
    try:
        return json.loads(f.read_text())
    except (OSError, ValueError):
        return None


def wait_dispatch_json(root, ok, proc, secs=30):
    """Poll dispatch/status.json until ok(record) holds; returns that record."""
    end = time.time() + secs
    while time.time() < end:
        rec = dispatch_json(root)
        if rec and ok(rec):
            return rec
        time.sleep(0.05)
    proc.kill()
    raise AssertionError(f"dispatch/status.json never matched (last {dispatch_json(root)}): {proc.communicate()[0]}")


def standing_proc(pid):
    """What wait_dispatch_json kills and reads on a timeout, for the standing supervisor `pid` (not
    this test's child)."""
    class P:
        def kill(self):
            try:
                os.killpg(pid, signal.SIGKILL)
            except OSError:
                pass

        def communicate(self):
            return (f"(standing dispatch, pid {pid})", None)
    return P()


class TestFakeClaudeHookStatus(unittest.TestCase):
    """T-547: the fake claude reads a PreToolUse hook's exit status as Claude Code does."""

    def run_fake(self, hook):
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "claude"
            fake.write_text(FAKE_CLAUDE)
            fake.chmod(0o755)
            settings = {"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [{"command": hook}]}]}}
            call = {"tool_name": "Write", "tool_input": {"file_path": str(Path(tmp) / "w"), "content": "x"}}
            decisions = Path(tmp) / "decisions.jsonl"
            env = clean_env(FAKE_BREAKDOWN_TOOLS=json.dumps([call]), FAKE_BREAKDOWN_DECISIONS=str(decisions))
            subprocess.run([str(fake), "--agent", "task-breakdown", "--settings", json.dumps(settings), "go"],
                           env=env, capture_output=True, text=True, check=True)
            return json.loads(decisions.read_text())["denied"], (Path(tmp) / "w").exists()

    def test_exit_2_refuses_with_stderr_as_the_reason(self):
        self.assertEqual(self.run_fake("echo nope >&2; exit 2"), (["nope"], False))

    def test_exit_2_beats_allow_json_on_stdout(self):
        self.assertEqual(self.run_fake("echo '{}'; echo nope >&2; exit 2"), (["nope"], False))

    def test_other_nonzero_status_is_a_non_blocking_error(self):
        self.assertEqual(self.run_fake("echo oops >&2; exit 1"), ([], True))

    def test_exit_0_without_output_allows(self):
        self.assertEqual(self.run_fake("exit 0"), ([], True))


class TestFakeClaudeProbe(unittest.TestCase):
    """T-903: the shell part of the fake claude answers dispatch's window probe as its Python part does."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.fake = Path(self.tmp.name) / "claude"
        self.fake.write_text(FAKE_CLAUDE)
        self.fake.chmod(0o755)

    def probe(self, *interpreter, **env):
        return sh(*interpreter, str(self.fake), "-p", "--max-turns", "1", cwd=self.tmp.name, env=clean_env(**env)).stdout

    def test_the_shell_prints_what_python_does(self):
        before, python, after = self.probe(), self.probe(sys.executable, "-S"), self.probe()
        self.assertIn('"seven_day"', python)
        self.assertIn(python, (before, after))  # two, as a window can reset between the calls

    def test_python_answers_when_a_variable_changes_the_answer(self):
        for env in ({"FAKE_FIVE_HOUR": "0.7"}, {"FAKE_FIVE_HOUR": ""}, {"FAKE_SEVEN_DAY": ""}, {"FAKE_RESETS_0": "5"},
                    {"FAKE_PROBE_LIMIT": "1"}):
            with self.subTest(env=env):
                self.assertEqual(self.probe(**env), self.probe(sys.executable, "-S", **env))
                self.assertNotEqual(self.probe(**env), self.probe())


class TestCopies(unittest.TestCase):
    """T-903: tests share templates, so a copy must never lead back to its source."""

    def test_a_write_to_a_copy_leaves_the_source_and_other_copies_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            one, two = Path(tmp) / "one", Path(tmp) / "two"
            for repo in (one, two):
                git_init(repo)
                self.assertEqual(sh("git", "status", "--porcelain", cwd=repo).stdout, "")
            (one / "README.md").write_text("mine\n")
            with open(one / ".git" / "config", "a") as f:
                f.write("[user]\n\tname = Other\n")
            sh("git", "commit", "-qam", "mine", cwd=one)
            git_init(Path(tmp) / "three")
            for repo in (two, Path(tmp) / "three"):
                self.assertEqual((repo / "README.md").read_text(), "hi\n")
                self.assertEqual(sh("git", "log", "--format=%s", cwd=repo).stdout, "init\n")
                self.assertEqual(sh("git", "config", "user.name", cwd=repo).stdout, "Tester\n")


if __name__ == "__main__":
    unittest.main()
