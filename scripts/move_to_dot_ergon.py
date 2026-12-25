#!/usr/bin/env python3
"""Move a project from ergon's old layout into .ergon/, once (T-919).

    python3 scripts/move_to_dot_ergon.py <project>            print the plan, change nothing
    python3 scripts/move_to_dot_ergon.py <project> --write    do it, then print the commit command

This file is not part of the installed package, and it does not import ergon.
Run it from your own terminal, after `ergon dispatch --stop`.

Invariants:
- Every check runs before the first change. A refusal leaves the project as it was.
- No file is deleted or overwritten. A move is a rename on one disk, so a file keeps its exact bytes.
  Only .ergon/config.toml and .gitignore are written. Only empty folders are removed.
- A step that fails undoes the steps before it.
- The config edit changes path strings only. The new text must parse to the old settings with those
  strings replaced, or the script refuses.
- A setting that the old config does not have gets no line. The new layout's defaults cover it.
"""
import argparse
import fcntl
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:
    raise SystemExit("this script needs Python 3.11 or newer")

OLD, NEW = ".ergon.toml", ".ergon/config.toml"
AGENTS = ("task-easy", "task-medium", "task-hard", "task-haiku", "task-sonnet", "task-opus",
          "task-breakdown", "task-diagnose", "task-review", "task-verify")
MESSAGE = "Move ergon's files into .ergon/"  # no task ID: the commit-msg hook refuses one here
STRING = re.compile(r"""#.*|"(?:[^"\\]|\\.)*"|'[^']*'""")  # a comment, or a one-line TOML string


class Refused(Exception):
    """A check or a git command failed. The text says why."""


def git(cwd, *args):
    r = subprocess.run(["git", "--no-optional-locks", "-C", str(cwd), *args], capture_output=True, text=True)
    if r.returncode:
        raise Refused(f"git {' '.join(args[:2])}: {(r.stderr or r.stdout).strip()}")
    return r.stdout


def under(path, folder):
    return path == folder or path.startswith(folder + "/")


def remap(path, pairs):
    """`path` after the moves in `pairs`, [(old, new)] with the longest old path first."""
    return next((new + path[len(old):] for old, new in pairs if under(path, old)), path)


# ---------- the plan ----------

class Plan:
    def __init__(self, home):
        self.home = home
        self.problems = []  # why the script refuses
        self.notes = []     # what a person must know or do by hand
        self.moves = []     # (how, old, new) in order; how: "git mv", "rename" or "git worktree move"
        self.pairs = []     # (old, new) of each path that changes, longest old path first
        self.links = {}     # git dir -> its worktrees that move, as absolute old paths
        self.config = self.ignore = None  # the new text of each file; None: no change
        self.held = []      # the open lock files, so that no ergon command starts during the move

    def rel(self, value, name):
        """A config path, relative to the project."""
        path = os.path.relpath(os.path.join(self.home, value), self.home)
        if path == "." or under(path, ".."):
            raise Refused(f"{name} = {value!r} is not a path inside the project")
        return path

    def tracked(self, path):
        return bool(git(self.home, "ls-files", "--", f":(literal){path}"))

    def ignored(self, path):
        # A folder pattern needs a path inside the folder.
        probe = f"{path}/x" if (self.home / path).is_dir() or not (self.home / path).exists() else path
        return subprocess.run(["git", "-C", str(self.home), "check-ignore", "-q", "--", probe],
                              capture_output=True).returncode == 0


def worktrees(git_dir):
    """{path: whether it is locked} for the linked worktrees of a repo that are still on disk."""
    out, path = {}, None
    for line in git(git_dir, "worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "):
            path = line[len("worktree "):]
            if os.path.isfile(os.path.join(path, ".git")):
                out[path] = False
        elif line.split(" ")[0] == "locked" and path in out:
            out[path] = True
    return out


def gitlinks(checkout):
    """The nested repos that the index of `checkout` lists."""
    return [e.split("\t", 1)[1] for e in git(checkout, "ls-files", "-sz").split("\0") if e.startswith("160000 ")]


def common_dir(checkout):
    return git(checkout, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()


def make_plan(home):
    p = Plan(home)
    text = (home / OLD).read_bytes().decode()
    try:
        cfg = tomllib.loads(text)
    except tomllib.TOMLDecodeError as err:
        raise SystemExit(f"refused: {OLD} does not parse: {err}")
    if "shared" in cfg:
        p.problems.append("the config has [shared]. Its state folder is a worktree of a branch that a team shares")

    settings = {}  # (table, key) -> the new value

    def place(key, default, target, table=""):
        """The old and new path of one setting. A path that is already in .ergon/ stays."""
        value = (cfg.get(table) or {}).get(key) if table else cfg.get(key)
        old = p.rel(value or default, key)
        new = old if under(old, ".ergon") else target(old)
        if value and new != old:
            settings[table, key] = new
        return old, new

    state = place("state", "tasks", lambda _: ".ergon/tasks")
    trees = place("worktrees", ".claude/worktrees", lambda _: ".ergon/worktrees")
    repros = place("repros", "tests/harden", lambda _: ".ergon/repros", "gates")
    files = [(OLD, NEW)]
    if cfg.get("concepts"):
        files.append(place("concepts", "", lambda _: ".ergon/concepts.toml"))
    for key in ("worker_rules", "policies", "retired"):
        if cfg.get(key):  # one inside the state folder moves with that folder
            pair = place(key, "", lambda old: remap(old, [state]) if under(old, state[0])
                         else f".ergon/{os.path.basename(old)}")
            if not under(pair[0], state[0]) and pair not in files:
                files.append(pair)
    agents = [(f".claude/agents/{n}.md", f".ergon/agents/{n}.md") for n in AGENTS
              if os.path.lexists(home / f".claude/agents/{n}.md")]
    files = [(old, new) for old, new in files + agents if old != new]
    folders = [(old, new) for old, new in (repros, state) if old != new]
    p.pairs = sorted({*files, *folders, *([trees] if trees[0] != trees[1] else [])}, key=lambda x: -len(x[0]))
    if any(under(state[0], x) for x in (trees[0], repros[0])):
        p.problems.append(f"the state folder {state[0]} is inside another folder that moves")

    plan_worktrees(p, cfg, trees)
    for old, new in files + folders:  # files first, as one can be inside a folder that moves
        if os.path.lexists(home / old):
            p.moves.append(("git mv" if p.tracked(old) else "rename", old, new))
        elif (old, new) not in (state, repros):
            p.notes.append(f"the config names {old}, but there is no such file")
    check_paths(p)
    check_running(p, state[0])
    p.config = edit_config(p, text, cfg, settings)
    p.ignore = edit_ignore(p, state, trees)

    approvers = (cfg.get("signing") or {}).get("approvers")
    if approvers and not under(remap(p.rel(approvers, "approvers"), p.pairs), ".ergon"):
        p.notes.append(f"[signing] approvers = {approvers!r} is outside .ergon/, and this script does not move it. "
                       "Move it by hand, and change its config line in the same commit")
    branch, trunk = git(home, "branch", "--show-current").strip(), cfg.get("trunk", "main")
    if branch != trunk:
        p.notes.append(f"this checkout is on {branch or 'no branch'}, not on the trunk {trunk}. "
                       "The move counts only when it is on the trunk")
    return p


def plan_worktrees(p, cfg, trees):
    """Move each entry of the worktrees folder. An entry that is no worktree moves too, as a plain folder.

    A worktree nested in another one moves with it. So does a worktree that git refuses to move
    because its index lists a nested repo. `git worktree repair` then corrects the links of both."""
    companions = [os.path.relpath(p.home / c["path"], p.home) for c in cfg.get("companion") or [] if c.get("path")]
    folder = p.home / trees[0]
    entries = sorted(os.listdir(folder)) if folder.is_dir() and trees[0] != trees[1] else []
    checkouts = [c for c in dict.fromkeys(companions + gitlinks(p.home)) if (p.home / c / ".git").exists()]
    for c in checkouts:
        if remap(c, p.pairs) != c:
            p.problems.append(f"the nested repo {c} is inside a folder that moves")
    dirs = {common_dir(p.home)} | {common_dir(p.home / c) for c in checkouts}
    for name in entries:  # a worktree of a repo that the config does not name
        if (folder / name / ".git").is_file():
            try:
                dirs.add(common_dir(folder / name))
            except Refused:
                p.notes.append(f"{trees[0]}/{name} has a broken link to its repo. It moves as a plain folder")
    owner = set()
    for d in sorted(dirs):
        if "\nprunable" in git(d, "worktree", "list", "--porcelain"):
            p.notes.append(f"{os.path.relpath(d, p.home)} lists worktrees that are gone from the disk. "
                           "`git worktree prune` in that repo clears them")
        for path, locked in worktrees(d).items():
            rel = os.path.relpath(path, p.home)
            if remap(rel, p.pairs) == rel:
                continue
            owner.add(rel)
            p.links.setdefault(d, []).append(path)
            if locked:
                p.problems.append(f"the worktree {rel} is locked. Unlock it with `git worktree unlock`")
            modules = Path(git(path, "rev-parse", "--absolute-git-dir").strip()) / "modules"
            if modules.is_dir() and any(modules.iterdir()):
                p.problems.append(f"the worktree {rel} has submodules, and git cannot move those")
    for name in entries:
        old, new = f"{trees[0]}/{name}", f"{trees[1]}/{name}"
        by_git = old in owner and not gitlinks(p.home / old)
        p.moves.append(("git worktree move" if by_git else "rename", old, new))


def check_paths(p):
    seen = set()
    for _, old, new in p.moves:
        if os.path.lexists(p.home / new):
            p.problems.append(f"{new} already exists, and {old} must move there")
        if new in seen:
            p.problems.append(f"two files must move to {new}. Rename one of them first")
        seen.add(new)
    for path in [old for _, old, _ in p.moves] + [".ergon", ".gitignore"]:
        if (p.home / path).resolve() != p.home / path:
            p.problems.append(f"{path} is a symlink or is behind one. Move it by hand")
    if subprocess.run(["git", "-C", str(p.home), "check-ignore", "-q", "--no-index", NEW],
                      capture_output=True).returncode == 0:
        p.problems.append(f"git ignores {NEW}. Change that rule first (`git check-ignore -v --no-index {NEW}`)")
    if (Path(common_dir(p.home)) / "MERGE_HEAD").exists():
        p.problems.append("a merge is in progress, and git cannot commit only some paths during one")
    edited = [old for old, _ in p.pairs] + [".gitignore"]
    for entry in git(p.home, "status", "--porcelain", "-z", "--no-renames").split("\0"):
        code, path = entry[:2], entry[3:]
        if not path:
            continue
        if code != "??" and any(under(path, x) for x in edited):
            p.problems.append(f"{path} has uncommitted changes. Commit them first")
        else:
            p.notes.append(f"not in the commit: {code} {path}")


# ---------- is something running ----------

def lock_free(p, path, keep=False):
    """Whether nobody holds the flock on `path`. Opens without a write, so the plan changes no file."""
    try:
        f = open(path, "r+")
    except FileNotFoundError:
        return True
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.close()
        return False
    if keep:
        p.held.append(f)
    else:
        f.close()
    return True


def alive(pid, group=False):
    if type(pid) is not int or pid <= 1:
        return False
    try:
        (os.killpg if group else os.kill)(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # it exists, as another user's
        pass
    return True


def read_json(text):
    try:
        value = json.loads(text)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def check_running(p, state):
    """Refuse while dispatch or a worker runs, or while a task's next step needs the old paths."""
    runs = p.home / state / "runs"
    if not lock_free(p, p.home / state / "items" / ".lock", keep=True):
        p.problems.append("an ergon command holds the state lock")
    if not lock_free(p, runs / "dispatch" / "standing.lock", keep=True):
        p.problems.append("a standing dispatch is running. Stop it with `ergon dispatch --stop`")
    status = runs / "dispatch" / "status.json"
    rec = read_json(status.read_text()) if status.exists() else {}
    if rec.get("state") != "stopped" and alive(rec.get("pid")):
        p.problems.append(f"dispatch is running: {status.relative_to(p.home)} names process {rec['pid']}")
    for f in sorted((runs / "dispatch" / "procs").glob("*.json")):
        if alive(read_json(f.read_text()).get("pgid"), group=True):
            p.problems.append(f"a process that dispatch started is still running: {f.relative_to(p.home)}")
    for f in sorted((runs / "workers").glob("*")):
        if not lock_free(p, f):
            p.problems.append(f"a worker is running on {f.name}")

    last = {}  # task -> its last event that says whether an API outage parked it
    history = runs / "history.jsonl"
    if history.exists():
        with open(history, encoding="utf-8", errors="replace") as f:
            for row in map(read_json, f):
                if row.get("event") in ("offline", "dispatch_claimed", "dispatched", "approved", "status"):
                    last[row.get("task")] = row["event"]
    for f in sorted([*(p.home / state).glob("items/*.md"), *(p.home / state).glob("epics/*/*.md")]):
        head = f.read_text(encoding="utf-8", errors="replace").split("\n---", 1)[0]
        t = {k: v.strip().strip("\"'") for k, v in re.findall(r"^(\w+):(.*)$", head, re.M)}
        name, now = t.get("id") or f.name, t.get("status")
        if now in ("doing", "review"):
            p.problems.append(f"{name} is at status {now}")
        elif now == "blocked" and (t.get("limited") or t.get("asking")) or now == "ready" and last.get(name) == "offline":
            p.problems.append(f"{name} is parked, and dispatch resumes it in its old worktree path")


# ---------- the two edits ----------

def edit_config(p, text, cfg, settings):
    """The config text with the new paths. A string elsewhere, as in [gates] protect, changes
    only when it is clearly a path: it is below a moved path, or it is one and has a `/` or `.`."""
    def swap(s):
        return s if any(s == old and not re.search(r"[/.]", old) for old, _ in p.pairs) else remap(s, p.pairs)

    def walk(v):
        if isinstance(v, dict):
            return {k: walk(x) for k, x in v.items()}
        return [walk(x) for x in v] if isinstance(v, list) else swap(v) if isinstance(v, str) else v

    want = walk(cfg)
    for (table, key), new in settings.items():
        (want[table] if table else want)[key] = new
    out, table = [], ""
    for line in text.splitlines(keepends=True):
        if head := re.match(r"\s*\[\[?\s*([\w.-]+)\s*\]\]?\s*(#.*)?$", line):
            table = head[1]
        key = re.match(r"\s*([\w-]+)\s*=", line)
        new = settings.get((table, key[1])) if key else None
        out.append(STRING.sub(lambda m: m[0] if m[0][0] == "#" else
                              f"{m[0][0]}{new or swap(m[0][1:-1])}{m[0][0]}", line))
    result = "".join(out)
    try:
        same = tomllib.loads(result) == want
    except tomllib.TOMLDecodeError:
        same = False
    if not same:
        p.problems.append(f"the script cannot edit {OLD} safely. Write each path setting on a line of its own, "
                          "as key = \"path\"")
    olds = [old for old, _ in p.pairs] + [".claude/agents"] * any(old.startswith(".claude/agents/") for old, _ in p.pairs)
    for line in out:
        if line.lstrip().startswith("#"):
            continue
        for old in olds:
            end = r"(?![\w-])" if re.search(r"[/.]", old) else r"/"  # `tasks` alone is also a plain word
            if re.search(rf"(?<![\w./-]){re.escape(old)}{end}", line):
                p.notes.append(f"this config line still names {old}. Check it by hand: {line.strip()}")
                break
    return result if result != text else None


def edit_ignore(p, state, trees):
    """.gitignore with the new paths. What git ignored before the move stays ignored after it."""
    path = p.home / ".gitignore"
    text = path.read_bytes().decode() if path.exists() else ""
    out, covered = [], []
    for line in text.splitlines(keepends=True):
        m = re.match(r"(!?/?)([^#\s].*?)(/?\s*)$", line)
        if m and ("/" in m[2] or m[1].endswith("/")):  # git matches a name with no slash in any folder
            line = m[1] + remap(m[2], p.pairs) + m[3]
            if not m[1].startswith("!"):
                covered.append(remap(m[2], p.pairs))
        out.append(line)
    probes = [(old, new) for how, old, new in p.moves
              if how == "rename" and old != OLD and old != state[0] and not under(old, trees[0])]
    if state[0] != state[1]:
        folder = p.home / state[0]
        names = {"items", "epics", "runs", *(os.listdir(folder) if folder.is_dir() else [])}
        probes += [(f"{state[0]}/{n}", f"{state[1]}/{n}") for n in sorted(names)]
    if trees[0] != trees[1]:
        probes.append(trees)
    add = []
    for old, new in probes:
        if p.ignored(old) and not any(under(new, c) for c in covered) and not p.ignored(new):
            is_file = (p.home / old).is_file()
            add.append(new if is_file else new + "/")
    result = "".join(out)
    if add:
        result += ("\n" if result and not result.endswith("\n") else "") + "\n".join(add) + "\n"
    return result if result != text else None


# ---------- print and do ----------

def changed_lines(old, new):
    """The lines that differ. An edit keeps the line count, apart from lines added at the end."""
    a, b = old.splitlines(), new.splitlines()
    return [(x, y) for x, y in zip(a, b) if x != y] + [(None, y) for y in b[len(a):]]


def show(p):
    print(f"plan for {p.home}:")
    for how, old, new in p.moves:
        print(f"  {how}: {old} -> {new}")
    tops = {old for how, old, _ in p.moves if how == "git worktree move"}
    for path in sorted(os.path.relpath(x, p.home) for paths in p.links.values() for x in paths):
        if path not in tops:
            print(f"  git worktree repair: {remap(path, p.pairs)}")
    for name, source, new in ((NEW, OLD, p.config), (".gitignore", ".gitignore", p.ignore)):
        if new is not None:
            path = p.home / source
            print(f"  edit {name}:")
            for before, after in changed_lines(path.read_bytes().decode() if path.exists() else "", new):
                print(f"    + {after}" if before is None else f"    - {before}\n    + {after}")
    for note in p.notes:
        print(f"  note: {note}")


def move(p, how, old, new):
    a, b = p.home / old, p.home / new
    b.parent.mkdir(parents=True, exist_ok=True)
    if how == "rename":
        if os.path.lexists(b):  # os.rename replaces a file without a word
            raise OSError(f"{new} already exists")
        os.rename(a, b)
    elif how == "git mv":
        git(p.home, "mv", "--", old, new)
    else:
        owner = next(d for d, paths in p.links.items() if str(a) in paths or str(b) in paths)
        git(owner, "worktree", "move", str(a), str(b))


def move_back(p, how, old, new):
    if os.path.lexists(p.home / new) and not os.path.lexists(p.home / old):  # else the move did not happen
        move(p, how, new, old)


def new_place(p, path):
    return str(p.home / remap(os.path.relpath(path, p.home), p.pairs))


def repair(p, place):
    for d, paths in p.links.items():
        git(d, "worktree", "repair", *map(place, paths))


def do(p):
    undo = [lambda: repair(p, str)]  # undone last, when each worktree is back
    try:
        for how, old, new in p.moves:
            undo.append(lambda how=how, old=old, new=new: move_back(p, how, old, new))  # first: Ctrl-C can hit the move
            move(p, how, old, new)
        repair(p, lambda path: new_place(p, path))
        for d, paths in p.links.items():
            listed = worktrees(d)
            for path in (new_place(p, x) for x in paths):  # both links: repo to worktree, and back
                if path not in listed or common_dir(path) != d:
                    raise Refused(f"git lost the worktree {path}")
        if p.config is not None:
            before = (p.home / NEW).read_bytes()
            undo.append(lambda: (p.home / NEW).write_bytes(before))
            (p.home / NEW).write_bytes(p.config.encode())
        if p.ignore is not None:  # last, so it needs no undo
            (p.home / ".gitignore").write_bytes(p.ignore.encode())
    except BaseException as err:
        print(f"failed: {err or type(err).__name__}. Undoing the steps so far", file=sys.stderr)
        for step in reversed(undo):
            try:
                step()
            except (OSError, Refused) as err2:
                print(f"could not undo a step: {err2}", file=sys.stderr)
        raise SystemExit("the move did not happen. Compare the project with the plan above before you run it again")
    for old in {os.path.dirname(old) for _, old, _ in p.moves} | {old for old, _ in p.pairs}:
        while old:  # only folders that are now empty: rmdir refuses any other
            try:
                (p.home / old).rmdir()
            except OSError:
                if (p.home / old).exists():
                    break
            old = os.path.dirname(old)


def commit_command(p, had_ignore):
    """The command that commits what the script changed, and nothing else. Untracked files stay out."""
    paths = [x for how, old, new in p.moves if how == "git mv" for x in (old, new)]
    git_c = f"git -C {shlex.quote(str(p.home))}"
    add = ""
    if p.ignore is not None and (not had_ignore or p.tracked(".gitignore")):
        paths.append(".gitignore")
        add = "" if had_ignore else f"{git_c} add -- .gitignore && "
    return f"{add}{git_c} commit -m {shlex.quote(MESSAGE)} -- {shlex.join(paths)}" if paths else None


def main(argv=None):
    ap = argparse.ArgumentParser(description="Move a project from ergon's old layout into .ergon/, once.")
    ap.add_argument("project", help="the main checkout of the project")
    ap.add_argument("--write", action="store_true", help="make the changes (default: print the plan only)")
    args = ap.parse_args(argv)
    if os.environ.get("CLAUDECODE") or os.environ.get("AI_AGENT"):
        raise SystemExit("refused: running inside an agent shell. This moves signed approvals and live task state, "
                         "so a person runs it from their own terminal")
    try:
        top, git_dir, common = git(args.project, "rev-parse", "--path-format=absolute", "--show-toplevel",
                                   "--git-dir", "--git-common-dir").splitlines()
    except (Refused, ValueError) as err:
        raise SystemExit(f"refused: {args.project} is not a main checkout: {err}")
    if not os.path.samefile(top, args.project) or not os.path.samefile(git_dir, common):
        raise SystemExit(f"refused: {args.project} is not a main checkout. It is a worktree or a folder in one")
    home = Path(top).resolve()
    if not (home / OLD).exists():
        if (home / NEW).exists():
            print(f"{home} has already moved: {NEW} is there and {OLD} is not. Nothing to do")
            return
        raise SystemExit(f"refused: {home} has no {OLD}, so it is not an ergon project")
    try:
        p = make_plan(home)
    except Refused as err:
        raise SystemExit(f"refused: {err}")
    show(p)
    if p.problems:
        raise SystemExit("refused, and nothing changed:\n" + "\n".join(f"  - {x}" for x in p.problems))
    if not args.write:
        print("nothing changed. Run it again with --write to make these changes")
        return
    had_ignore = (home / ".gitignore").exists()
    do(p)
    command = commit_command(p, had_ignore)
    print(f"moved. Commit it to the trunk with:\n\n{command}\n" if command else
          "moved. Git tracks none of these files, so there is nothing to commit")


if __name__ == "__main__":
    main()
