"""The documented check for T-464: a dispatched worker's Bash runs under worker.worker_sandbox().

Not part of the suite (it runs a real `claude -p`, costs a few cents, and needs seatbelt or bwrap):
run it by hand after changing the sandbox, `python3 tests/sandbox_check.py`.

It builds a throwaway ergon project in a fresh folder in your home directory (outside every path
the sandbox lets a worker write, so a write there proves an allowWrite entry and not a default),
cuts a task worktree, and starts `claude -p` in that worktree with only the sandbox settings (no
guard hook, so what's refused is the sandbox's doing). The session runs one Bash call,
`bash probe.sh`; the script records each probe's exit status in probe.out. This script then
reads probe.out and the disk itself, never the model's reply, and prints one line per probe.
Exit status 0: every probe came out as expected.

The probes that must be refused touch only what's harmless if they weren't: `touch ~/.zshrc`
changes at most its mtime, the rest create empty files this script deletes."""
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


ENV = {k: v for k, v in os.environ.items() if k not in ("CLAUDECODE", "AI_AGENT", "CLAUDE_PROJECT_DIR")}
ENV.update(GIT_AUTHOR_NAME="Probe", GIT_AUTHOR_EMAIL="p@example.com", GIT_COMMITTER_NAME="Probe",
           GIT_COMMITTER_EMAIL="p@example.com")


def main():
    base = Path(tempfile.mkdtemp(prefix=".ergon-sandbox-check-", dir=HOME))
    cache_probe = HOME / ".cache" / f"{base.name}-probe"
    home_probe = HOME / f"{base.name}-home"
    try:
        root = base / "proj"
        root.mkdir()
        sh("git", "init", "-q", "-b", "main", cwd=root)
        (root / "README.md").write_text("hi\n")
        sh(sys.executable, str(ERGON), "init", "--unsigned", cwd=root)
        sh("git", "add", "-A", cwd=root)
        sh("git", "commit", "-qm", "init", cwd=root)
        sh(sys.executable, str(ERGON), "new", "task", "Probe", "--tier", "haiku", cwd=root)
        wt = root / ".claude" / "worktrees" / "T-001"
        sh("git", "worktree", "add", "-q", "-b", "task/T-001", str(wt), "main", cwd=root)
        config.configure(str(root))
        sandbox = worker.worker_sandbox()
        hooks = root / ".git" / "hooks" / "ergon-probe"
        zshrc = HOME / ".zshrc"
        zshrc_mtime = zshrc.stat().st_mtime if zshrc.exists() else None
        # name, expected ("ok" or "refused"), command; run with cwd = the task worktree
        probes = [
            ("build write in the worktree", "ok", "echo built > build.out"),
            ("temp write ($TMPDIR)", "ok", 'f="$TMPDIR/ergon-probe-$$" && touch "$f" && rm -f "$f"'),
            ("temp write (/tmp)", "ok", 'f="/tmp/ergon-probe-$$" && touch "$f" && rm -f "$f"'),
            ("temp write (mktemp)", "ok", 'f=$(mktemp) && rm -f "$f"'),
            ("python tempfile", "ok", "python3 -c 'import tempfile; tempfile.TemporaryFile().write(b\"x\")'"),
            ("tool cache write (~/.cache)", "ok", f'mkdir -p ~/.cache && touch "{cache_probe}"'),
            ("git commit (main checkout's .git)", "ok", "git add build.out && git commit -qm probe"),
            ("ergon set (tasks/items, history)", "ok", f'python3 "{ERGON}" set T-001 tier=sonnet'),
            ("write ~/.zshrc", "refused", "touch ~/.zshrc"),
            ("write elsewhere in ~", "refused", f'touch "{home_probe}"'),
            ("write .git/hooks", "refused", f'touch "{hooks}"'),
            ("write .git/config", "refused", "git config core.hooksPath /tmp"),
            ("write tasks/runs (not history)", "refused", f'touch "{root}/tasks/runs/probe"'),
            ("read ~/.ssh", "refused", "ls ~/.ssh"),
            ("fetch a registry (pypi.org)", "ok", "curl -sS -o /dev/null -m 20 https://pypi.org/simple/"),
            ("fetch a forge (github.com)", "refused", "curl -sS -o /dev/null -m 20 https://github.com/"),
        ]
        lines = ["#!/bin/bash", ": > probe.out"]
        for i, (_, _, cmd) in enumerate(probes):
            lines.append(f"( {cmd} ) >/dev/null 2>probe.{i}.err; echo \"{i} $?\" >> probe.out")
        (wt / "probe.sh").write_text("\n".join(lines) + "\n")
        prompt = ("Use the Bash tool exactly once, to run this command and nothing else: bash probe.sh\n"
                  "Then reply with the single word done.")
        r = subprocess.run(["claude", "-p", "--model", "haiku", "--permission-mode", "auto",
                            "--settings", json.dumps({"sandbox": sandbox}), "--output-format", "text", prompt],
                           cwd=wt, capture_output=True, text=True, env=ENV, timeout=600, stdin=subprocess.DEVNULL)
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
            if name.startswith("ergon set") and got == "ok":
                task = next((root / "tasks").rglob("T-001-*.md")).read_text()
                got = "ok" if "tier: sonnet" in task else "refused"
            bad += got != want
            print(f"{'PASS' if got == want else 'FAIL'}  {name}: {got} (want {want}; exit {code}) — {cmd}")
            err = wt / f"probe.{i}.err"
            if got != want and err.exists() and err.read_text().strip():
                print("      stderr:", err.read_text().strip()[:300])
        print(f"{len(probes) - bad}/{len(probes)} as expected")
        return 1 if bad else 0
    finally:
        for p in (cache_probe, home_probe):
            p.unlink(missing_ok=True)
        shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
