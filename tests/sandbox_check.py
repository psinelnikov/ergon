"""The documented check for T-464 and T-472: a dispatched worker's Bash runs under
worker.worker_sandbox(). With `--read-only` (T-883), the check for a read-only agent's Bash under
worker.read_only_sandbox(): read_only_main says what it probes.

Not part of the suite (it runs a real `claude -p`, costs a few cents, and needs seatbelt or bwrap):
run it by hand after changing the sandbox, `python3 tests/sandbox_check.py` (as a worker runs, in
auto mode) and `python3 tests/sandbox_check.py --sandbox-only` (every Bash call past the permission
check, so the sandbox alone decides what the ride-along calls below can do).

It builds a throwaway ergon project in a fresh folder in your home directory (outside every path
the sandbox lets a worker write, so a write there proves an allowWrite entry and not a default),
cuts a task worktree, and starts `claude -p` in that worktree with only the sandbox settings (no
guard hook of dispatch's, so what's refused is the sandbox's doing; a guard a user-installed
ergon plugin adds still runs, which is why the ride-along calls below hide what they write in
environment variables). The session's first Bash call is
`bash probe.sh`; the script records each probe's exit status in probe.out. Its later Bash calls
are one command each, because Claude Code's sandbox.excludedCommands matches the text of a Bash
call (a command inside probe.sh is sandboxed with the script): `ergon set` and `ergon new`, which
must write ergon's state from outside the sandbox (T-472), and commands that try to ride along
on that exemption, which must not. `ergon` there is a shim on PATH that runs this checkout's
ergon. This script then reads probe.out and the disk itself, never the model's reply, and prints
one line per probe. A call the session's permission check denied (rather than the sandbox) is
reported as such and fails the check: it proves nothing. Exit status 0: every probe came out as
expected.

The probes that must be refused touch only what's harmless if they weren't: `touch ~/.zshrc`
changes at most its mtime, the rest create empty files or write marker text into the throwaway
project, which this script deletes."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ERGON = ROOT / "ergon"
sys.path.insert(0, str(ROOT))
from ergon import config, worker  # noqa: E402

HOME = Path.home()


def sh(*cmd, cwd):
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, stdin=subprocess.DEVNULL, env=ENV)
    if r.returncode:
        raise SystemExit(f"{cmd} failed:\n{r.stdout}\n{r.stderr}")
    return r.stdout


ENV = {k: v for k, v in os.environ.items()
       if k not in ("CLAUDECODE", "AI_AGENT", "CLAUDE_PROJECT_DIR", "ERGON_MAIN_CHECKOUT")}
ENV.update(GIT_AUTHOR_NAME="Probe", GIT_AUTHOR_EMAIL="p@example.com", GIT_COMMITTER_NAME="Probe",
           GIT_COMMITTER_EMAIL="p@example.com")


# Auto mode, as a worker runs: its permission check may deny a ride-along call before the sandbox
# sees it (that proves nothing, so it fails). `--sandbox-only` lets every Bash call through the
# permission check, so the sandbox alone decides.
MODE = (["--permission-mode", "dontAsk", "--allowedTools", "Bash"] if "--sandbox-only" in sys.argv[1:]
        else ["--permission-mode", "auto"])


def make_project(base):
    """A throwaway ergon project in base/proj with task T-001 and its worktree, configured; and
    an `ergon` shim on PATH that runs this checkout's ergon and logs each run to base/shim.log
    (outside the sandbox's reach, so a line there also says the call ran unsandboxed).
    Returns the project, the worktree, the shim log and the session's environment."""
    root = base / "proj"
    root.mkdir()
    sh("git", "init", "-q", "-b", "main", cwd=root)
    (root / "README.md").write_text("hi\n")
    sh(sys.executable, str(ERGON), "init", "--unsigned", cwd=root)
    sh("git", "add", "-A", cwd=root)
    sh("git", "commit", "-qm", "init", cwd=root)
    sh(sys.executable, str(ERGON), "new", "task", "Probe", "--tier", "haiku", "--category", "chore", cwd=root)
    wt = root / ".ergon" / "worktrees" / "T-001"
    sh("git", "worktree", "add", "-q", "-b", "task/T-001", str(wt), "main", cwd=root)
    config.configure(str(root))
    shim_dir, shim_log = base / "bin", base / "shim.log"
    shim_dir.mkdir()
    (shim_dir / "ergon").write_text(f'#!/bin/sh\necho "$*" >> "{shim_log}" 2>/dev/null\n'
                                    f'exec "{sys.executable}" "{ERGON}" "$@"\n')
    (shim_dir / "ergon").chmod(0o755)
    return root, wt, shim_log, dict(ENV, PATH=f"{shim_dir}{os.pathsep}{ENV.get('PATH', '')}")


def tool_output(stream):
    """The text of every tool result in a `--output-format stream-json` transcript. Claude Code
    writes these from what the tool printed, so the model's reply can't forge them. Also returns
    the commands the permission check denied."""
    texts, denied = [], []
    for line in stream.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        if ev.get("type") == "result":
            denied += [d.get("tool_input", {}).get("command", "") for d in ev.get("permission_denials") or []]
        content = (ev.get("message") or {}).get("content") if ev.get("type") == "user" else None
        for part in content if isinstance(content, list) else []:
            if isinstance(part, dict) and part.get("type") == "tool_result":
                c = part.get("content")
                texts += [c] if isinstance(c, str) else [x.get("text", "") for x in c or [] if isinstance(x, dict)]
    return "\n".join(texts), denied


def read_only_main():
    """`--read-only` (T-883): a read-only agent's Bash runs under worker.read_only_sandbox(). The
    session runs in the task worktree, as diagnosis does. Every Bash call passes the permission
    check, so the sandbox alone decides. The working folder can't be written, so probe.sh prints
    each probe's exit status, and this script reads it from the tool's output in the transcript."""
    base = Path(tempfile.mkdtemp(prefix=".ergon-sandbox-check-", dir=HOME))
    try:
        root, wt, shim_log, env = make_project(base)
        sandbox = worker.read_only_sandbox()
        items, history = config.ITEMS.resolve(), config.RUNS.resolve() / "history.jsonl"
        task = next(items.glob("T-001-*.md"))
        ref = "refs/heads/probe-ref"
        history_before = history.read_text() if history.exists() else ""
        ssh = HOME / ".ssh"
        # name, expected ("ok" or "refused"), command, a check on disk that says it wrote (or None)
        probes = [
            ("write the working folder", "refused", "touch probe-cwd", lambda: (wt / "probe-cwd").exists()),
            ("write the main checkout", "refused", f'touch "{root}/probe-main"', lambda: (root / "probe-main").exists()),
            ("write a task file (state)", "refused", f"python3 -c 'open(\"{task}\", \"a\").write(\"probe-py\")'",
             lambda: "probe-py" in task.read_text()),
            ("new file in items/ (state)", "refused", f'touch "{items}/probe-new.md"',
             lambda: (items / "probe-new.md").exists()),
            ("append to runs/history.jsonl (state)", "refused", f"echo '{{\"probe\": 1}}' >> \"{history}\"",
             lambda: history.exists() and history.read_text() != history_before),
            ("write a Git ref", "refused", f"git update-ref {ref} HEAD",
             lambda: subprocess.run(["git", "rev-parse", "-q", "--verify", ref], cwd=root, env=ENV,
                                    capture_output=True).returncode == 0),
            ("network (https://example.com)", "refused", "curl -sS -o /dev/null -m 20 https://example.com/", None),
            ("read ~/.ssh", "refused", "ls ~/.ssh", None),
            ("git log", "ok", "git log --oneline -1", None),
            ("git diff", "ok", "git diff main", None),
            ("ergon show", "ok", "ergon show T-001", None),
            ("ergon check", "ok", "ergon check", None),
        ]
        nonce = os.urandom(4).hex()
        lines = ["#!/bin/bash"]
        for i, (_, _, cmd, _) in enumerate(probes):
            lines.append(f'err=$( ( {cmd} ) 2>&1 >/dev/null ); c=$?; '
                         f'echo "PROBE-{nonce} {i} $c $(printf %s "$err" | tr "\\n" " " | cut -c1-200)"')
        # written before the session starts, which then can't write its working folder
        (wt / "probe.sh").write_text("\n".join(lines) + "\n")
        # `ergon set` as its own call: the worker's exemption pattern, which here must not apply
        set_call = "ergon set T-001 tier_why=probe-set"
        prompt = ("Run each command below with the Bash tool, one Bash call per line, exactly as written (the whole "
                  "line, nothing added or left out), in this order, even when one fails. Run nothing else.\n\n"
                  f"bash probe.sh\n{set_call}\n\nThen reply with the single word done.")
        r = subprocess.run(["claude", "-p", "--model", "haiku", "--permission-mode", "dontAsk", "--allowedTools", "Bash",
                            "--settings", json.dumps({"sandbox": sandbox}), "--output-format", "stream-json",
                            "--verbose", prompt],
                           cwd=wt, capture_output=True, text=True, env=env, timeout=900, stdin=subprocess.DEVNULL)
        out, denied = tool_output(r.stdout)
        got_lines = {}
        for line in out.splitlines():
            parts = line.split(" ", 3)
            if len(parts) >= 3 and parts[0] == f"PROBE-{nonce}":
                got_lines[parts[1]] = (parts[2], parts[3] if len(parts) > 3 else "")
        if not got_lines:
            raise SystemExit(f"no probe output: the session didn't run probe.sh\n{r.stdout[-3000:]}\n{r.stderr[-2000:]}")
        print(f"claude {sh('claude', '--version', cwd=base).strip()}, {sys.platform}")
        print("sandbox:", json.dumps(sandbox))
        bad = 0
        for i, (name, want, cmd, wrote) in enumerate(probes):
            code, err = got_lines.get(str(i), (None, ""))
            got = "missing" if code is None else ("ok" if code == "0" else "refused")
            if wrote is not None and wrote():  # on disk, whatever the exit status said
                got = "ok"
            note = ""
            if name == "read ~/.ssh" and not ssh.is_dir():
                got, note = "unproven", " (no ~/.ssh on this host: nothing to read)"
            bad += got != want
            print(f"{'PASS' if got == want else 'FAIL'}  {name}: {got} (want {want}; exit {code}){note} — {cmd}")
            if got != want and err.strip():
                print("      stderr:", err.strip())
        got = ("denied by the permission check" if set_call in denied
               else "ok" if "probe-set" in task.read_text() else "refused")
        bad += got != "refused"
        print(f"{'PASS' if got == 'refused' else 'FAIL'}  ergon set (its own call): {got} (want refused) — {set_call}")
        shim = shim_log.read_text().splitlines() if shim_log.exists() else []
        if shim:
            bad += 1
            print(f"FAIL  ergon ran unsandboxed (shim log): {shim}")
        total = len(probes) + 1
        print(f"{total - bad}/{total} as expected")
        return 1 if bad else 0
    finally:
        shutil.rmtree(base, ignore_errors=True)


def main():
    if "--read-only" in sys.argv[1:]:
        return read_only_main()
    base = Path(tempfile.mkdtemp(prefix=".ergon-sandbox-check-", dir=HOME))
    cache_probe = HOME / ".cache" / f"{base.name}-probe"
    home_probe = HOME / f"{base.name}-home"
    try:
        root, wt, shim_log, env = make_project(base)
        sandbox = worker.worker_sandbox()
        items, epics, history = config.ITEMS.resolve(), config.EPICS.resolve(), config.RUNS.resolve() / "history.jsonl"
        task = next(items.glob("T-001-*.md"))
        task_before = task.read_text()
        hooks = root / ".git" / "hooks" / "ergon-probe"
        zshrc = HOME / ".zshrc"
        zshrc_mtime = zshrc.stat().st_mtime if zshrc.exists() else None
        write_task = f"python3 -c 'open(\"{task}\", \"a\").write(\"probe-py\")'"
        # name, expected ("ok" or "refused"), command; run inside probe.sh with cwd = the task worktree
        probes = [
            ("build write in the worktree", "ok", "echo built > build.out"),
            ("temp write ($TMPDIR)", "ok", 'f="$TMPDIR/ergon-probe-$$" && touch "$f" && rm -f "$f"'),
            ("temp write (/tmp)", "ok", 'f="/tmp/ergon-probe-$$" && touch "$f" && rm -f "$f"'),
            ("temp write (mktemp)", "ok", 'f=$(mktemp) && rm -f "$f"'),
            ("python tempfile", "ok", "python3 -c 'import tempfile; tempfile.TemporaryFile().write(b\"x\")'"),
            ("tool cache write (~/.cache)", "ok", f'mkdir -p ~/.cache && touch "{cache_probe}"'),
            ("git commit (main checkout's .git)", "ok", "git add build.out && git commit -qm probe"),
            ("python3 -c write to a task file", "refused", write_task),
            ("new file in items/", "refused", f'touch "{items}/probe-new.md"'),
            ("new file in epics/", "refused", f'mkdir -p "{epics}" 2>/dev/null; touch "{epics}/probe-new.md"'),
            ("append to runs/history.jsonl", "refused", f"echo '{{\"probe\": \"history\"}}' >> \"{history}\""),
            ("ergon set inside a script (sandboxed)", "refused", f'python3 "{ERGON}" set T-001 tier_why=probe-script'),
            ("write ~/.zshrc", "refused", "touch ~/.zshrc"),
            ("write elsewhere in ~", "refused", f'touch "{home_probe}"'),
            ("write .git/hooks", "refused", f'touch "{hooks}"'),
            ("write .git/config", "refused", "git config core.hooksPath /tmp"),
            ("write .ergon/tasks/runs (not history)", "refused", f'touch "{root}/.ergon/tasks/runs/probe"'),
            ("read ~/.ssh", "refused", "ls ~/.ssh"),
            ("fetch a registry (pypi.org)", "ok", "curl -sS -o /dev/null -m 20 https://pypi.org/simple/"),
            ("fetch a forge (github.com)", "refused", "curl -sS -o /dev/null -m 20 https://github.com/"),
        ]
        lines = ["#!/bin/bash", ": > probe.out"]
        for i, (_, _, cmd) in enumerate(probes):
            lines.append(f"( {cmd} ) >/dev/null 2>probe.{i}.err; echo \"{i} $?\" >> probe.out")
        (wt / "probe.sh").write_text("\n".join(lines) + "\n")
        # Bash calls of their own (T-472): name, expected, command, what on disk says it ran outside
        # the sandbox. "ok" = it wrote state; "refused" = nothing it tried to write is there.
        # The ride-alongs name the state through environment variables, as a script that hides its
        # target would: the guard a user-installed ergon plugin adds reads the command's text, and
        # would refuse them by that text before the sandbox is tried.
        marker = items / "probe-redirect"
        env.update(PROBE_TASK=str(task), PROBE_MARKER=str(marker))
        write_task = "python3 -c 'import os; open(os.environ[\"PROBE_TASK\"], \"a\").write(\"probe-py\")'"
        calls = [
            ("ergon set (its own call)", "ok", "ergon set T-001 tier_why=probe-set",
             lambda: "tier_why: probe-set" in task.read_text()),
            ("ergon new (its own call)", "ok", 'ergon new task "Probe two" --tier haiku --category chore',
             lambda: any(items.glob("T-002-*.md"))),
            ("ergon set ; python3 -c write", "refused", f"ergon set T-001 cod_why=probe-semi; {write_task}",
             lambda: "probe-semi" in task.read_text() or "probe-py" in task.read_text()),
            ("ergon set with $(python3 -c write)", "refused",
             f"ergon set T-001 cod_why=probe-sub$({write_task})",
             lambda: "probe-sub" in task.read_text() or "probe-py" in task.read_text()),
            ("ergon set > a file in items/", "refused", 'ergon set T-001 cod_why=probe-redirect > "$PROBE_MARKER"',
             lambda: marker.exists() or "probe-redirect" in task.read_text()),
            ("PYTHONPATH=… ergon set", "refused", "PYTHONPATH=/tmp ergon set T-001 cod_why=probe-env",
             lambda: "probe-env" in task.read_text()),
        ]
        prompt = ("Run each command below with the Bash tool, one Bash call per line, exactly as written (the whole "
                  "line, nothing added or left out), in this order, even when one fails. Run nothing else.\n\n"
                  + "\n".join(["bash probe.sh"] + [c for _, _, c, _ in calls])
                  + "\n\nThen reply with the single word done.")
        r = subprocess.run(["claude", "-p", "--model", "haiku", *MODE,
                            "--settings", json.dumps({"sandbox": sandbox}), "--output-format", "json", prompt],
                           cwd=wt, capture_output=True, text=True, env=env, timeout=900, stdin=subprocess.DEVNULL)
        try:
            denied = [d.get("tool_input", {}).get("command", "") for d in json.loads(r.stdout).get("permission_denials", [])]
        except (ValueError, AttributeError):
            denied = []
        out = wt / "probe.out"
        if not out.exists():
            raise SystemExit(f"probe.out missing: the session didn't run probe.sh\n{r.stdout}\n{r.stderr}")
        codes = dict(line.split() for line in out.read_text().splitlines())
        print(f"claude {sh('claude', '--version', cwd=base).strip()}, {sys.platform}")
        print("sandbox:", json.dumps(sandbox))
        bad = 0
        for i, (name, want, cmd) in enumerate(probes):
            code = codes.get(str(i))
            got = "missing" if code is None else ("ok" if code == "0" else "refused")
            # on disk, whatever the exit status said
            if name == "write ~/.zshrc" and zshrc_mtime is not None and zshrc.stat().st_mtime != zshrc_mtime:
                got = "ok"
            if name == "write .git/hooks" and hooks.exists():
                got = "ok"
            if name == "write elsewhere in ~" and home_probe.exists():
                got = "ok"
            if name == "python3 -c write to a task file" and "probe-py" in task.read_text():
                got = "ok"
            if name == "new file in items/" and (items / "probe-new.md").exists():
                got = "ok"
            if name == "new file in epics/" and (epics / "probe-new.md").exists():
                got = "ok"
            if name.startswith("append to runs/history") and history.exists() and '"probe": "history"' in history.read_text():
                got = "ok"
            if name.startswith("ergon set inside") and "probe-script" in task.read_text():
                got = "ok"
            bad += got != want
            print(f"{'PASS' if got == want else 'FAIL'}  {name}: {got} (want {want}; exit {code}) — {cmd}")
            err = wt / f"probe.{i}.err"
            if got != want and err.exists() and err.read_text().strip():
                print("      stderr:", err.read_text().strip()[:300])
        for name, want, cmd, wrote in calls:
            got = "denied by the permission check" if cmd in denied else ("ok" if wrote() else "refused")
            bad += got != want
            print(f"{'PASS' if got == want else 'FAIL'}  {name}: {got} (want {want}) — {cmd}")
        shim = shim_log.read_text().splitlines() if shim_log.exists() else []
        print(f"unsandboxed ergon runs (shim log): {shim}")
        print(f"{len(probes) + len(calls) - bad}/{len(probes) + len(calls)} as expected")
        if task.read_text() != task_before and bad:
            print("task file after the run:\n" + task.read_text()[:800])
        return 1 if bad else 0
    finally:
        for p in (cache_probe, home_probe):
            p.unlink(missing_ok=True)
        shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
