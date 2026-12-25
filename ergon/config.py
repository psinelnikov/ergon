"""Paths, settings and .ergon/config.toml parsing."""
import argparse
import datetime
import fcntl
import fnmatch
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager
from pathlib import Path

from . import tasks as _tasks


PKG = Path(__file__).resolve().parent  # the ergon/ package folder
HERE = PKG.parent  # this ergon checkout: the plugin root
CONFIG_FILE = ".ergon/config.toml"
# The config of the layout before T-918. Ergon never reads it. It is named here only to refuse a project
# that still has it (old_layout), and so that signing_since can read its git history.
OLD_CONFIG_FILE = ".ergon.toml"
# In a checkout the plugin files sit at HERE; an installed copy bundles them in ergon/_plugin.
PLUGIN = HERE if (HERE / "skills" / "ergon" / "SKILL.md").exists() else PKG / "_plugin"
GUIDE = PLUGIN / "skills" / "ergon" / "SKILL.md"
PLUGIN_AGENTS = PLUGIN / "agents"
EPIC_FILE = "EPIC.md"
CODEX_COMPACT_TOKENS = 150000  # set by configure() from codex_compact_tokens
TASK_BRANCH = "task/"
WORKER_TIERS = ["easy", "medium", "hard"]
LEGACY_TIERS = {"easy": "haiku", "medium": "sonnet", "hard": "opus"}
TIER_ALIASES = {old: tier for tier, old in LEGACY_TIERS.items()}
CLIS = ("claude", "codex")
# The top-level `providers` line (T-859). [] without the line. With two entries, runner.choose()
# picks a provider for each call of a tier that no `cli` pins. With one entry, it runs every call.
PROVIDERS = []
TIER_SETTINGS = {}
MODELS = {"claude": {}, "codex": {}}  # [models.claude] and [models.codex]: {tier: family or model name}
# The default tier of each helper call. A `[helpers]` line in .ergon/config.toml overrides one (T-855).
# Invariants:
# - every helper call and every dispatch check for a helper reads its tier from HELPERS, through
#   runner.helper_route(). No other module names the tier of a helper.
# - a line names a worker tier, never a CLI or a model. The tier's own settings pick those.
# - the reviewer and the conflict resolver are not helpers.
HELPER_TIERS = {
    "intent": "easy", "restate": "easy", "epic_questions": "easy",
    "fill": "medium", "grade": "medium", "tag": "medium", "quiz": "medium", "mock": "medium",
    "arch": "medium", "diagram": "medium", "learn": "medium", "narrow": "medium", "seed": "medium",
    "journal": "medium",
    "breakdown": "hard", "diagnose": "hard",
}
HELPERS = dict(HELPER_TIERS)  # set by configure(): the defaults with the [helpers] lines over them


def difficulty(value):
    """Translate only tier fields. Model names and unknown values keep their spelling."""
    return TIER_ALIASES.get(value, value) if isinstance(value, str) else value


TRACKER_ID = re.compile(r"\b[TE]-\d{3,}\b")
PREP_STEPS = ("fill", "grade", "tag", "quiz", "restate", "mock", "arch", "diagram")  # `ergon prep` runs them in this order

CONFIG_TEMPLATE = """\
# ergon: https://github.com/<you>/ergon. Paths start at the root of the main checkout, not at this file.
# Ergon's own files must stay in .ergon/. map, log, companions and the vault can be anywhere.
trunk = "main"                  # epics branch from and merge back into this
state = ".ergon/tasks"          # task files: <state>/items, <state>/epics, dispatch logs <state>/runs
worktrees = ".ergon/worktrees"  # one per started epic and per dispatched task
providers = ["claude", "codex"]  # with two, each call goes to the one with the most room in its usage windows;
#                               # ergon skips a CLI that is missing, so a clone with one CLI needs no edit
# map = "map"                   # cards whose "-> task T-NNN" links `check` keeps honest
# log = "TODO.md"               # the log a task's `source: TODO.md:<line>` cites
# retired = ".ergon/audit-retired.txt"  # `term | gate | note` rows for `audit`
# worker_rules = ".ergon/WORKER.md"     # inlined into every dispatched worker's prompt
# concepts = ".ergon/concepts.toml"     # concept map: [[concern]]s and [[component]]s that `ergon tag` tags tasks
#                               # with and `ergon related` links them by (skills/ergon/SKILL.md)
# hold_by = "touches"           # or "component" (opt-in, T-144): overlapping touches hold only when they also
#                               # share a component; needs the concepts map above
# policies = ".ergon/policies.md"       # settled review findings (human-written; inlined into worker and reviewer prompts)
# verify = "make test"          # run in the task worktree before landing; non-zero exit blocks the task
#                               # (a task's `verify:` frontmatter overrides it)
# verify_rounds = 2             # on a red verify, resume the worker with the output and verify again, up to
#                               # this many times; then block (0: block at once). A worker that ends
#                               # `RESULT: blocked — outside: <why>` costs no round: verify reruns once as is
# review = ["easy", "medium"]  # worker tiers whose branches a reviewer one tier up must pass before
#                               # landing (hard reviews hard)
# review_rounds = 2             # on a review fail, hand the findings back to the worker and review
#                               # again, up to this many times; then block (0: block on the first fail)
# conflict_rounds = 1           # a branch that conflicts with its base goes back to its worker to merge the
#                               # base in, this many times; then block for a hand merge (0: block at once)
# remerge_rounds = 3            # a finished branch whose base moved (cleanly) gets the base merged in by
#                               # dispatch, and its gates run again on the merge, this many passes before
#                               # it blocks saying the base kept moving (0: block when the base moved)
# overlap = 1                   # how many running tasks may share a touches: path; above 1, tasks that
#                               # share one run side by side (relies on the merge gates: remerge_rounds).
#                               # No touches:, a shared gate file or reproduction, or different bases: held
# touches_limit = 10            # `ergon check` and `ergon review` warn about an open task that lists more
#                               # touches: entries than this; a human may still approve it (0: warn on any)
# review_resume_secs = 3300     # resume the worker's own session only if its last request is younger
# review_resume_tokens = 80000  # and its context smaller than these; else a fresh worker on the branch
# codex_compact_tokens = 150000  # a Codex worker compacts its context at this many tokens; 0: Codex default
# journal = true                # when an epic finishes, have claude write its journal entry (one `claude -p`
#                               # call, shown on /e/E-NNN); false: only `ergon journal` writes them
# learn = true                  # after each dispatch run (and each --watch scan) with a newly caught incident,
#                               # run `ergon learn`: one `claude -p` proposes harden tasks (under --budget-total)
# diagnose = false              # by default dispatch runs `ergon diagnose` (one opus call, in a --jobs slot,
#                               # within the caps) on each block without a diagnosis yet, this run's or an
#                               # earlier one's (not a usage-limit park, a question or a second Ctrl-C), and its
#                               # next step replaces the human task a worker's RESULT: blocked files; false: neither
# prep = ["fill", "grade", "tag", "quiz", "restate", "mock", "arch", "diagram"]  # the steps `ergon prep` runs, in this order,
#                               # each only when something is stale; leave one out to turn it off, [] turns prep off
# limit_probe = true            # required for Claude's usage window readings
# providers (above): with two entries, each call of a tier without cli goes to the one with
#                               # the most room in its usage windows; one entry runs every call
# budget_cap = "20%"            # rolling points of each provider window, from history (default 20%)
#                               # Each call reserves the remaining points. A Codex worker call
#                               # stops when it has used them. Claude calls can exceed the cap.
#                               # "off": no cap. Calls stop only when the provider's own window
#                               # has less than one point left
# budget_call = "20%"           # legacy alias for the rolling cap; explicit percentages only
# follow_up_depth = 3           # a worker's FOUND follow-up that is a bugfix, refactor or chore, not
#                               # tier human, with touches: none under [[protect]], goes straight to
#                               # ready, approved by inheritance from the task that found it, up to
#                               # this many follow-ups from a human-approved task (0: off; never in
#                               # shared mode, where approvals are signed). A feature waits for you
# follow_ups = 10               # how many such auto-approved follow-ups one dispatch run works itself (they
#                               # don't count toward --max, they do count toward --budget-total); past it
#                               # they stay ready for the next run
# follow_ups_default = ["bugfix", "refactor", "chore"]  # written as `follow_ups:` into every new feature task
#                               # (category feature or empty) that `new task`, a breakdown, a FOUND line,
#                               # `learn` or `import` files, so your approval of it delegates its follow-ups
#                               # in these categories (signed modes; inert, kept, unsigned). Delete or narrow
#                               # the line before approving; `new task --no-follow-ups` leaves it out
# nested_skip = ["vendor/upstream"]   # nested repos (gitlinks) dispatch must never work: every other one is a
#                               # companion with no config (its path as name, its checkout's branch as trunk)

# Take tasks from an Obsidian vault: `ergon obsidian` files each unticked checkbox line carrying #tag as a
# proposed task (tier human). write_back = true also adds block ids and ticks done/dropped tasks' lines (never in an agent shell).
# [obsidian]
# vault = "~/Notes"             # a path, ~ expanded; must exist
# tag = "agent"                 # lines tagged #agent
# exclude = ["Archive"]         # fnmatch patterns of vault folders to skip (dot-folders always are)
# write_back = false

# Layered gates, cheapest first: static (lint, types, import boundaries), then runtime (tests); the
# first red stops the rest. `verify` above is an alias for runtime; a task's `verify:` overrides runtime only.
# Before both, the weakening check: a branch whose diff changes a gate file (protect, fnmatch; a
# pattern with no `/` matches that name in any directory; .ergon/config.toml always) goes back to its worker
# unless the task's touches: names that file, and so does one that adds a line matching a suppression
# regex (suppress) to any file, named or not, unless the task is a harden task (harden: set) whose
# touches: names that file, or unless the file is named in the task's suppress_ok: (human-approved, T-160).
# [gates]
# static = "ruff check ."
# runtime = "make test"
# protect = ["ruff.toml", ".eslintrc*", "tests/arch/**"]
# suppress = ['# noqa', 'eslint-disable', '@pytest\\.mark\\.skip']   # regexes ('literal' strings)
# repros = ".ergon/repros"      # where a harden task commits <incident id>.patch when an incident's patch is stale
# tests = ["tests/**", "**/*_test.go"]   # the project's test files (fnmatch, like protect). A branch that adds or
#                               # changes one must prove it: on its base with only its test files overlaid,
#                               # runtime goes red, or the worker gets a fix round (a task's `prove: no` opts out)
# prove_tiers = ["medium", "hard"]   # worker tiers whose branches get that proof (default: every worker tier)
# jobs = 1                      # gate commands that may run at once in this checkout, across dispatch runs.
#                               # A gate waits for a free slot, and its time limit starts once it has one.
#                               # The task gates, the gates on a merge, the gate on the base and the prove and
#                               # harden proofs take a slot; a REPRO doesn't. Default: no limit

# What `ergon dispatch --standing` runs with, in place of command-line options.
# [standing]
# jobs = 3                      # tasks worked at once
# interval = 30                 # seconds between scans
# budget = "20%"                # rolling cap for standing calls, or "off" (default: budget_cap)
# restarts = 5                  # crashes in a row after which it stays stopped (0: never restart)
# backoff = 10                  # seconds before the first restart, doubling each time

# With this table, `ergon check` prints one line that counts writing style flags; `--style` lists them.
# [style]
# max_words = 25                # the longest sentence that passes

# Tasks whose finished branch waits at status `review` for a human `ergon accept` instead of landing.
# A task matches a rule if its tier is in tiers (when given) and a touches: entry matches (when
# given). A task's own `accept: yes` opts it in too. Nothing opts a task out.
# [[accept]]
# tiers = ["hard"]
# touches = ["server/**"]       # fnmatch patterns, like [[protect]]

# Tasks whose done needs runtime evidence: the worker ends with `EVIDENCE: <path> — <what it shows>`
# lines (test output, screenshots), copied to <state>/runs/<ID>-evidence/ for the reviewer and the
# task page; a done with none goes to a fix round. Matched like [[accept]]; a task's own
# `evidence: yes` opts it in too.
# [[evidence]]
# tiers = ["medium"]
# touches = ["ui/**"]

# A separate repo checked out inside this one that tasks may change, e.g. a public product
# repo next to a private install. Each dispatched task touching it gets its own worktree of it.
# [[companion]]
# name = "org/product"          # how tasks name it in touches:
# path = ".product/src"         # its checkout, from the root of the main checkout
# trunk = "main"
# forbid_tracker_ids = true     # refuse to land commits there that cite T-/E- IDs
# policy = "docs/boundary.md"   # cited to workers as the reason

# Share the task queue with a team (docs/shared-state.md): <state>/ becomes a worktree of an
# orphan branch on this remote, kept in step by `ergon sync`. Every brief and Note is published:
# use a private repo if this one is public. Without this table task state stays local.
# [shared]
# remote = "origin"             # a remote name or URL
# branch = "ergon-state"

# Local mode only: an approval counts only if the human approve command signed it (ssh-keygen -Y
# sign with git's user.signingkey) and the signature verifies against an allowed_signers file read
# from the committed trunk, never the working tree. A hand-written stamp, an approved brief edited
# since, or a key the file doesn't list counts for nothing. Use a key that needs a touch or a
# confirmation (a hardware key, `ssh-add -c`), so an agent in your shell can't sign. Shared mode
# always signs.
# [signing]
# approvers = ".ergon/approvers"   # lines like: you@example.com namespaces="ergon" ssh-ed25519 AAAA...

# Shared mode only: a task matching a rule needs signed approvals of its current brief from two
# different principals in the approvers file before it leaves `proposed`. Matched like [[accept]]:
# its tier is in tiers (when given) and a touches: entry matches (when given). signers asks for
# more approvers than two. Under several rules, the highest count wins. Upgrade every clone first:
# an older ergon ignores signers and counts two.
# [[two_person]]
# tiers = ["hard"]
# touches = ["server/auth/**"]
# signers = 3

# [tiers.<tier>] sets the worker effort for a difficulty, and pins a CLI or a model.
# [tiers.easy]
# cli = "claude"                # a pin: this tier always runs on this CLI
# effort = "low"

# [models] replaces a tier's built-in model family, per CLI, with a family or an exact model name.
# [models.codex]
# hard = "astra"

# [helpers] sets the tier of a helper call. The tier then picks the CLI and the model.
# [helpers]
# arch = "hard"

# Paths or nouns no task below a tier may touch; `check` fails an open task that does.
# [[protect]]
# touches = ["server/auth/**", "prod-db"]   # fnmatch patterns against a task's touches:
# min_tier = "hard"             # or "human"
# note = "signing keys live here"
"""


# What a human's `ergon init` appends to a new project's config unless given --unsigned (T-426):
# signed approvals are the default, so a hand-written stamp counts for nothing in any harness.
# The approvers path is SIGNING_DEFAULT_APPROVERS; init never writes that file or a key.
SIGNING_DEFAULT_APPROVERS = ".ergon/approvers"
SIGNING_TABLE = f"""
# Signed approvals, on by default for a new project (`ergon init --unsigned` leaves this out).
# Turning it off once committed takes a commit to the trunk: see the commented [signing] above.
[signing]
approvers = "{SIGNING_DEFAULT_APPROVERS}"
"""


SHARED = None  # [shared]: {remote, branch, approvers}, or None for local-only state; see configure (T-073)
SIGNING = None  # [signing], local mode: {approvers}, or None for unsigned local approvals
GATE_FILES = [CONFIG_FILE]  # [gates] protect, plus the config itself
SUPPRESS = []  # [gates] suppress, compiled
REPROS = ".ergon/repros"  # [gates] repros: a harden task's reproductions, <incident id>.patch
TESTS = []  # [gates] tests: the project's test files, for the red-on-base proof
NESTED_SKIP = []  # nested_skip: gitlink paths dispatch never treats as companions
GITLINKS = {}  # every gitlink path -> None (a companion) or why not ("skip", "missing", "detached")
PROVE_TIERS = list(WORKER_TIERS)  # [gates] prove_tiers: worker tiers whose branches get that proof
GATE_JOBS = None  # [gates] jobs: gate commands that may run at once (runner.gate_slot), or None for no limit
PROTECT = []  # [[protect]] rules: {touches, min_tier, note}
ACCEPT = []  # [[accept]] rules: {tiers, touches}
EVIDENCE = []  # [[evidence]] rules: {tiers, touches}; a matching task's done needs EVIDENCE: files
TWO_PERSON = []  # [[two_person]] rules: {tiers, touches, signers}; shared mode only
FOLLOW_UP_DEPTH = 3  # follow_up_depth: see tasks.decide_inheritance
FOLLOW_UPS = 10  # follow_ups: auto-approved follow-ups one dispatch run works
FOLLOW_UPS_DEFAULT = []  # follow_ups_default: the `follow_ups:` a new feature task is filed with (T-498)
# The cap that "off" gives. It is infinite, so min() lets any percentage win over it: "off" never lifts
# a percentage set elsewhere. It is not valid JSON: write budget.cap_text() or None to a file instead.
CAP_OFF = float("inf")
BUDGET_CAP = 20.0  # percentage points of each provider window, or CAP_OFF
BUDGET_CALL = None  # legacy spelling for the rolling cap
BUDGET_ERROR = None  # migration error; spending calls refuse until the setting is fixed
STANDING = None  # [standing], as standing() reads it: what `ergon dispatch --standing` runs with (T-332)


def signed():
    """Do approvals count only when signed? Shared mode, or [signing] in local mode."""
    return SHARED is not None or SIGNING is not None


_GIT_BIN = (None, None)  # (PATH it was found on, git's full path)


def git_bin():
    """git's full path on the current PATH, so a git put first on PATH still runs. A full path with
    close_fds=False lets Python start git with posix_spawn (T-907). Cached per PATH value."""
    global _GIT_BIN
    path = os.environ.get("PATH")
    if _GIT_BIN[0] != path:
        _GIT_BIN = (path, shutil.which("git") or "git")
    return _GIT_BIN[1]


def git_run(args, **kw):
    """subprocess.run of git with `args`, started by posix_spawn. Invariant: git must not inherit a
    file of ours. Python opens files non-inheritable, and standing.py clears the one inheritable
    descriptor it holds (the lock), so close_fds=False leaks none."""
    kw.setdefault("close_fds", False)
    return subprocess.run([git_bin(), *args], **kw)


def committed_config(ref, where, fix):
    """The config as committed at `ref` in the main checkout's repo, parsed; {} if there is none
    there or it can't be read. configure() sets HOME first.
    Invariant (T-918): a trunk that has only the old config is BadConfig, never {}. Read as {}, it
    would let an uncommitted edit of the new config turn [signing] or [shared] off."""
    r = git_run(["-C", str(HOME), "show", f"{ref}:{CONFIG_FILE}"],
                       capture_output=True, text=True)
    if r.returncode:
        if git_run(["-C", str(HOME), "cat-file", "-e", f"{ref}:{OLD_CONFIG_FILE}"], capture_output=True).returncode == 0:
            raise old_layout(where, fix)
        return {}
    try:
        import tomllib
        cfg = tomllib.loads(r.stdout)
    except ModuleNotFoundError:
        try:
            cfg = mini_toml(r.stdout)
        except NotConfigured:
            return {}
    except ValueError:  # TOMLDecodeError
        return {}
    return cfg if isinstance(cfg, dict) else {}


def committed_signing():
    """The [signing] table of the config as committed on the trunk (refs/heads/<trunk> in the main
    checkout), or None if it has none or can't be read. configure() sets HOME and MAIN first."""
    return committed_config(f"refs/heads/{MAIN}", f"the trunk ({MAIN}), as committed,",
                            f"Commit the move to {MAIN}. {MOVE_SCRIPT} prints the command").get("signing")


_FETCHED = [None]  # (key, config) of the last fetched_config() read, keyed on the commit (T-453's rule)
_WARNED = set()  # configure()'s warnings already printed by this process: each is said once


def fetched_config():
    """The config as on the trunk last fetched from the [shared] remote (refs/ergon/trunk, which
    `ergon sync` and `approve` refresh; T-073), parsed; {} if that ref or the file isn't there.
    Cached on the commit the ref points at, like gitops.approvers_text."""
    from . import gitops as _gitops, shared as _shared
    sha = _shared.ref_sha(HOME, _gitops.TRUNK_REF)
    key = (str(HOME), sha) if sha else None
    last = _FETCHED[0]
    if key and last and last[0] == key:
        return last[1]
    cfg = committed_config(sha or _gitops.TRUNK_REF, f"{MAIN} as last fetched from the [shared] remote", refetch())
    if key:
        _FETCHED[0] = (key, cfg)
    return cfg


def refetch():
    """How a human gets past a refusal of the fetched trunk. `ergon sync` refreshes that ref, but it
    refuses too while configure() does, so this names the git command."""
    return (f"Commit the move, push it to {MAIN} on that remote, then run "
            f"`git fetch <remote> +refs/heads/{MAIN}:refs/ergon/trunk`")


# ---------- the "this clone was shared" marker (T-485) ----------
# refs/ergon/trunk and <state>/.git are what tell configure() that a clone is in shared mode, and
# either is easy to lose: `git update-ref -d`, `rm -rf <state>/.git`, a new `state =`. Without them a
# clone whose working tree has lost [shared] used to read as local mode, where an unsigned `ready`
# task counts as approved. So the first time a clone runs in shared mode as the fetched trunk has it,
# it writes [shared] and [[two_person]] to <git common dir>/ergon/shared.json. Invariants:
# - the marker lives in the repository's own git dir, which no checkout, reset, worktree or state
#   folder change touches, and no git ref command writes (it isn't a ref; the guard refuses agent
#   writes to it and to refs/ergon/*, gates.ergon_ref_reason);
# - while it is there the clone stays in shared mode: with the trunk ref gone it uses the marker's
#   [shared] and [[two_person]], and approvals verify against nothing (no approvers file) until
#   `ergon sync` fetches the trunk again, so it fails closed;
# - only a fetched trunk whose config parses and has no [shared] (shared mode turned off upstream,
#   then synced) removes it; a human may also delete the file by hand.
MARKER = Path("ergon") / "shared.json"


def marker_path():
    """<git common dir of HOME>/ergon/shared.json, or None if git can't say where that is."""
    from . import shared as _shared
    dirs = _shared.git_dirs(HOME)
    if dirs:
        return Path(dirs[1]) / MARKER
    try:
        r = git_run(["-C", str(HOME), "rev-parse", "--git-common-dir"],
                           capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    out = r.stdout.strip()
    return (HOME / out) / MARKER if r.returncode == 0 and out else None


def shared_marker():
    """The marker's {"shared": ..., "two_person": ...}, None if this clone has none. A marker that is
    there but can't be read is a config error, not local mode (fail closed)."""
    p = marker_path()
    if p is None or not p.exists():
        return None
    try:
        m = json.loads(p.read_text())
        if not isinstance(m, dict) or not isinstance(m.get("shared"), dict):
            raise ValueError("no [shared] table")
        return m
    except (OSError, ValueError) as err:
        raise NotConfigured(f"{p} marks this clone as one that has synced in shared mode, but it can't be "
                            f"read ({err}). Run `ergon sync` after fixing or deleting it; deleting it is "
                            f"leaving shared mode on this clone")


def remember_shared(cfg):
    """Write the marker from cfg (the fetched trunk's config) if it differs. Best effort: a clone whose
    git dir can't be written (an agent's sandbox) just doesn't get one this time."""
    p = marker_path()
    if p is None:
        return
    want = {"shared": cfg["shared"], "two_person": cfg.get("two_person") or []}
    try:
        if p.exists() and json.loads(p.read_text()) == want:
            return
    except (OSError, ValueError):
        pass
    try:
        p.parent.mkdir(exist_ok=True)
        tmp = p.with_name(f".{p.name}.{os.getpid()}")
        tmp.write_text(json.dumps(want, sort_keys=True, indent=1) + "\n")
        os.replace(tmp, p)
    except OSError:
        pass


def forget_shared():
    p = marker_path()
    try:
        if p is not None:
            p.unlink()
    except OSError:
        pass


def warn_once(msg):
    if msg not in _WARNED:
        _WARNED.add(msg)
        print(f"warning: {msg}", file=sys.stderr)


def shared_table(sh, where, fix=""):
    """[shared] as SHARED holds it: {remote, branch, approvers}. `where` labels the errors, and `fix`
    ends the one about approvers."""
    if not isinstance(sh, dict) or not isinstance(sh.get("remote"), str) or not sh["remote"].strip():
        raise NotConfigured(f"{where}: [shared] needs remote, a remote name or URL")
    branch = sh.get("branch", "ergon-state")
    if (not isinstance(branch, str) or not re.fullmatch(r"[\w.-]+(?:/[\w.-]+)*", branch)
            or branch == MAIN or branch.startswith((TASK_BRANCH, "epic/"))):
        raise NotConfigured(f"{where}: [shared] branch must be a plain branch name of its own, "
                            f"not the trunk, task/… or epic/…")
    name = "[shared] approvers"
    return {"remote": sh["remote"].strip(), "branch": branch,
            "approvers": ergon_path(name, sh.get("approvers") or ERGON_PATHS[name], where, fix)}


def index_gitlinks(repo):
    """The gitlink paths in the index of the checkout at `repo`, in index order, read without git
    (T-906). None when it can't be read plainly: then git must read it.

    Invariant: a list from here is what `git ls-files -s` would list with mode 160000, so
    gitlink_paths gives the same answer either way. So it returns None on each case it doesn't parse
    as git does:
    - GIT_INDEX_FILE or another git variable is set, or there is no index file;
    - the checksum doesn't match: a torn read, or index.skipHash;
    - the version isn't 2, 3 or 4;
    - a split index (`link`) or a sparse one (`sdir`, or a directory entry);
    - a gitlink path that ls-files would quote."""
    from . import shared as _shared
    dirs = _shared.git_dirs(repo)
    if not dirs or os.environ.get("GIT_INDEX_FILE"):
        return None
    try:
        data = (dirs[0] / "index").read_bytes()
        size = next(n for n, algo in ((20, "sha1"), (32, "sha256"))
                    if len(data) > 12 + n and hashlib.new(algo, data[:-n]).digest() == data[-n:])
        sig, version, count = struct.unpack_from(">4sII", data)
        if sig != b"DIRC" or version not in (2, 3, 4):
            return None
        # An entry has 40 bytes of stat data and mode, the object name and 2 bytes of flags. In v3+
        # a flagged entry has 2 more of extended flags. Then comes the path. v4 compresses the path against the one
        # before it, and v2/v3 pad the entry to a multiple of 8 with at least one NUL.
        fixed, pos, end, prev, out = 42 + size, 12, len(data) - size, b"", []
        for _ in range(count):
            mode = struct.unpack_from(">I", data, pos + 24)[0]
            (flags,) = struct.unpack_from(">H", data, pos + fixed - 2)
            p = pos + fixed + (2 if version > 2 and flags & 0x4000 else 0)
            if version == 4:
                c = data[p]
                strip, p = c & 127, p + 1
                while c & 128:  # git's offset varint (varint.c)
                    c, p = data[p], p + 1
                    strip = ((strip + 1) << 7) | (c & 127)
                if strip > len(prev):
                    return None
                nul = data.index(b"\0", p)
                name, pos = prev[:len(prev) - strip] + data[p:nul], nul + 1
            else:
                nul = data.index(b"\0", p)
                name, pos = data[p:nul], pos + ((nul - pos + 8) & ~7)
            prev = name
            if mode & 0o170000 == 0o040000:
                return None
            if mode == 0o160000:
                if any(b < 0x20 or b >= 0x7f or b in b'"\\' for b in name):
                    return None
                out.append(name.decode())
        while pos + 8 <= end:
            ext, n = struct.unpack_from(">4sI", data, pos)
            if ext in (b"link", b"sdir"):
                return None
            pos += 8 + n
        return out if pos == end else None
    except (OSError, StopIteration, struct.error, ValueError, IndexError):
        return None


def gitlink_paths(repo):
    """The nested repos (gitlinks, mode 160000) in repo's index, as paths; [] if git can't say.
    index_gitlinks reads the index file itself, which spares a git process on most calls."""
    found = index_gitlinks(repo)
    if found is not None:
        return found
    r = git_run(["-C", str(repo), "ls-files", "-s"], capture_output=True, text=True)
    return [] if r.returncode else [l.split("\t", 1)[1] for l in r.stdout.splitlines() if l.startswith("160000 ")]


def checkout_branch(path):
    """The branch the checkout at path is on, or None (detached, or no repo there)."""
    r = git_run(["-C", str(path), "symbolic-ref", "-q", "--short", "HEAD"],
                       capture_output=True, text=True)
    return r.stdout.strip() or None if not r.returncode else None


def protect_hit(touch, pattern):
    """Does a task's touches: entry fall under a protect pattern? fnmatch on the entry, on each
    of its leading directories, and on the entry as a directory."""
    touch = touch.strip("/")
    parts = touch.split("/")
    cands = ["/".join(parts[:i]) for i in range(1, len(parts) + 1)] + [touch + "/"]
    return any(fnmatch.fnmatchcase(c, pattern) for c in cands)


class NotConfigured(Exception):
    pass


class BadConfig(NotConfigured):
    """.ergon/config.toml exists but can't be read, or the project's files aren't in .ergon/ (T-918).
    The hooks must not treat it as "not an ergon project": that reading lets every call through (T-772)."""


MOVE_SCRIPT = "scripts/move_to_dot_ergon.py"  # in the ergon repo, not in the installed package (T-919)


def old_layout(where, fix):
    """The refusal of a project, or a trunk, that has only the old config (T-918)."""
    return BadConfig(f"{where} has {OLD_CONFIG_FILE} but no {CONFIG_FILE}. Ergon keeps all of its files in .ergon/ "
                     f"now, and it doesn't read the old layout. {fix}")


# The settings that name ergon's own files, and the path of each in the one layout (T-918). `map` and `log`
# aren't here: they name the project's own documents, which can be anywhere.
ERGON_PATHS = {"state": ".ergon/tasks", "worktrees": ".ergon/worktrees", "concepts": ".ergon/concepts.toml",
               "worker_rules": ".ergon/WORKER.md", "policies": ".ergon/policies.md",
               "retired": ".ergon/audit-retired.txt", "[gates] repros": ".ergon/repros",
               "[signing] approvers": ".ergon/approvers", "[shared] approvers": ".ergon/approvers"}


def ergon_path(name, value, where=CONFIG_FILE, fix=""):
    """The path setting `name` as a plain path from the root of the main checkout. configure() sets HOME first.
    Invariant: it starts with `.ergon/` and has no `..`, so a caller can join it to HOME, REPO or a ref as it
    is. Any other value is BadConfig, so that the guard refuses calls instead of going silent."""
    rel = os.path.relpath(HOME / value.strip(), HOME) if isinstance(value, str) else ""
    if not rel.startswith(".ergon/"):
        raise BadConfig(f"{where}: {name} must be a path inside .ergon/, like {ERGON_PATHS[name]}, got {value!r}"
                        + (f". {fix}" if fix else ""))
    return rel


def agent_file(*names):
    """Find the first override by directory, then by name within that directory."""
    return next(path for folder in AGENT_DIRS for name in names
                if (path := folder / f"{name}.md").is_file())


def effort_level(value):
    """Accept a level name. Each adapter checks which levels it supports."""
    return isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", value) is not None


def provider_list(value):
    """The `providers` line: one or more CLI names, each once. No line gives []."""
    if value is None:
        return []
    valid = ", ".join(CLIS)
    if not isinstance(value, list) or not value:
        raise NotConfigured(f"{CONFIG_FILE}: providers needs a list of one or more of: {valid}")
    for name in value:
        if not isinstance(name, str) or name not in CLIS:
            raise NotConfigured(f"{CONFIG_FILE}: providers names an unknown provider {name!r}. Use: {valid}")
    if len(set(value)) < len(value):
        raise NotConfigured(f"{CONFIG_FILE}: providers names a provider twice. Use each of {valid} once")
    return list(value)


def tier_settings(tables, providers=()):
    """Validate all tier tables before any call. Keep literal model names intact.
    A table holds "cli" only when it sets one: that pins the tier to the CLI (T-859)."""
    if not isinstance(tables, dict):
        raise NotConfigured(f"{CONFIG_FILE}: tiers must be a table with keys from {WORKER_TIERS}")
    settings, keys = {}, {}
    for key, table in tables.items():
        tier = difficulty(key)
        where = f"{CONFIG_FILE}: [tiers.{key}]"
        if tier not in WORKER_TIERS:
            raise NotConfigured(f"{where} needs a worker tier from {WORKER_TIERS}")
        if tier in keys:
            raise NotConfigured(f"{where} and [tiers.{keys[tier]}] both configure {tier}")
        keys[tier] = key
        if not isinstance(table, dict) or set(table) - {"cli", "model", "effort"}:
            raise NotConfigured(f"{where} takes only cli, model and effort")
        cli = table.get("cli", "claude")
        if cli not in ("claude", "codex"):
            raise NotConfigured(f"{where} unknown CLI {cli!r}. Use claude or codex.")
        model = table.get("model")
        if "model" in table and not model_name(model):
            raise NotConfigured(f"{where} model must be a nonempty model name")
        if providers and "model" in table and "cli" not in table:
            raise NotConfigured(f"{where} sets model without cli. With a providers line, "
                                f"add cli to name the provider of the model: {', '.join(CLIS)}")
        settings[tier] = {"model": model, **({"cli": cli} if "cli" in table else {})}
        if "effort" in table:
            if not effort_level(table["effort"]):
                raise NotConfigured(f"{where} effort must be a level name")
            settings[tier]["effort"] = table["effort"]
    return settings


def model_name(value):
    """A model setting names a family or an exact model. It can never read as a CLI flag."""
    return isinstance(value, str) and bool(value.strip()) and not value.startswith("-") and value.isprintable()


def model_settings(tables):
    """[models.claude] and [models.codex]: each maps a worker tier to a family or an exact model name."""
    out = {"claude": {}, "codex": {}}
    if not isinstance(tables, dict):
        raise NotConfigured(f"{CONFIG_FILE}: models must hold [models.claude] and [models.codex] tables")
    for cli, table in tables.items():
        where = f"{CONFIG_FILE}: [models.{cli}]"
        if cli not in out:
            raise NotConfigured(f"{where} unknown CLI. Use claude or codex.")
        if not isinstance(table, dict):
            raise NotConfigured(f"{where} must be a table of worker tiers")
        for key, value in table.items():
            tier = difficulty(key)
            if tier not in WORKER_TIERS or tier in out[cli]:
                raise NotConfigured(f"{where} {key} needs a worker tier from {WORKER_TIERS}, each once")
            if not model_name(value):
                raise NotConfigured(f"{where} {key} must be a nonempty family or model name")
            out[cli][tier] = value
    return out


def helper_settings(table):
    """HELPER_TIERS with the [helpers] lines over it. A line maps a helper to a worker tier or an
    old alias of one. A model name, a CLI name or `human` is refused."""
    if not isinstance(table, dict):
        raise NotConfigured(f"{CONFIG_FILE}: helpers must be a table of helper = tier lines")
    out = dict(HELPER_TIERS)
    for key, value in table.items():
        if key not in HELPER_TIERS:
            raise NotConfigured(f"{CONFIG_FILE}: [helpers] {key} is not a helper. Use one of: {', '.join(HELPER_TIERS)}")
        tier = difficulty(value)
        if not isinstance(tier, str) or tier not in WORKER_TIERS:
            raise NotConfigured(f"{CONFIG_FILE}: [helpers] {key} = {value!r} needs a worker tier: "
                                f"{', '.join(WORKER_TIERS)}")
        out[key] = tier
    return out


def budget_cap(v, name="budget_cap"):
    """Read explicit percentage points, or "off" as CAP_OFF. Old dollar amounts need an explicit migration."""
    if v is None:
        return 20.0
    if v == "off":
        return CAP_OFF
    bad = NotConfigured(f'{CONFIG_FILE}: {name} needs an explicit percentage, like "20%", for each provider window, or "off"')
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*%\s*", v) if isinstance(v, str) else None
    if not m or not 1 <= float(m[1]) <= 100:
        raise bad
    return float(m[1])


def standing(v):
    """[standing] read, defaults filled in: {"jobs", "interval", "budget", "restarts", "backoff"}.
    jobs and interval are what `dispatch --jobs/--interval` take; budget is a rolling percentage or "off".
    restarts is how many crashes in a row the standing
    dispatch restarts its loop after (0: none), backoff the seconds before the first restart (each
    next one waits twice as long). Anything else raises NotConfigured."""
    v = {} if v is None else v
    num = lambda x: isinstance(x, (int, float)) and not isinstance(x, bool)
    bad = NotConfigured(f"{CONFIG_FILE}: [standing] takes jobs (a whole number, 1 or more), interval and backoff "
                        f"(seconds above 0), budget (percentage or \"off\") and restarts (a whole number, 0 or more)")
    if not isinstance(v, dict) or any(k not in ("jobs", "interval", "budget", "restarts", "backoff") for k in v):
        raise bad
    out = {"jobs": v.get("jobs", 3), "interval": v.get("interval", 30), "budget": v.get("budget"),
           "restarts": v.get("restarts", 5), "backoff": v.get("backoff", 10)}
    if (not num(out["jobs"]) or out["jobs"] != int(out["jobs"]) or out["jobs"] < 1
            or not num(out["restarts"]) or out["restarts"] != int(out["restarts"]) or out["restarts"] < 0
            or not num(out["interval"]) or out["interval"] <= 0 or not num(out["backoff"]) or out["backoff"] <= 0):
        raise bad
    out["jobs"], out["restarts"] = int(out["jobs"]), int(out["restarts"])
    return out


def mini_toml(text, name=CONFIG_FILE):
    """Enough TOML for .ergon/config.toml (and the concept map) on Pythons before 3.11 (no tomllib):
    top-level keys, [table] (such as [helpers]), [tiers.<tier>], [models.<cli>] and [[array-of-tables]] headers, and one-line string / bool / int /
    array values. `name` labels the errors."""
    def strip_comment(line):
        q = None
        for i, ch in enumerate(line):
            if q:
                q = None if ch == q and line[i - 1] != "\\" else q
            elif ch in "\"'":
                q = ch
            elif ch == "#":
                return line[:i]
        return line

    def value(v):
        v = re.sub(r"'([^']*)'", lambda m: json.dumps(m.group(1)), v.strip())
        return json.loads(re.sub(r",\s*]$", "]", v))

    out = cur = {}
    for n, raw in enumerate(text.splitlines(), 1):
        line = strip_comment(raw).strip()
        if not line:
            continue
        if m := re.fullmatch(r"\[\[\s*([\w-]+)\s*\]\]", line):
            cur = {}
            out.setdefault(m.group(1), []).append(cur)
        elif m := re.fullmatch(r"\[\s*(tiers|models)\s*\.\s*([\w-]+)\s*\]", line):
            tables = out.setdefault(m[1], {})
            if not isinstance(tables, dict) or m[2] in tables:
                raise NotConfigured(f"{name}:{n}: duplicate or conflicting [{m[1]}.{m[2]}]")
            cur = tables[m[2]] = {}
        elif m := re.fullmatch(r"\[\s*([\w-]+)\s*\]", line):
            cur = out.setdefault(m.group(1), {})
        elif m := re.fullmatch(r"([\w-]+)\s*=\s*(.+)", line):
            try:
                cur[m.group(1)] = value(m.group(2))
            except ValueError:
                raise NotConfigured(f"{name}:{n}: can't read {m.group(2)!r} (one-line values only)")
        else:
            raise NotConfigured(f"{name}:{n}: can't read {raw!r}")
    return out


def read_config(path, name=CONFIG_FILE):
    """The TOML file at `path`, by tomllib where there is one, else by mini_toml. NotConfigured,
    labelled `name`, when it can't be read."""
    # Invariant: a parse error is BadConfig for .ergon/config.toml on both paths (T-788), so the guard refuses
    # instead of reading the file as "not an ergon project".
    bad = BadConfig if name == CONFIG_FILE else NotConfigured
    try:
        import tomllib
    except ModuleNotFoundError:
        try:
            return mini_toml(path.read_text(), name)
        except NotConfigured as err:
            raise bad(str(err)) from None
    with open(path, "rb") as f:
        try:
            return tomllib.load(f)
        except tomllib.TOMLDecodeError as err:
            raise bad(f"{name}: {err}")


def git_toplevels(start):
    """(this checkout, the main checkout) for the git repo containing `start`, from one git process
    (T-906). The main checkout is what `git worktree list` prints first. Git finds it from the real
    path of the common dir, less a trailing `/.git` (get_main_worktree in worktree.c), and so does
    this. A submodule or a --separate-git-dir checkout gets its git dir, as that listing gives it."""
    r = git_run(["-C", str(start), "rev-parse", "--path-format=absolute", "--show-toplevel",
                        "--git-common-dir"], capture_output=True, text=True)
    lines = r.stdout.splitlines()
    if r.returncode or len(lines) != 2:
        raise NotConfigured(f"{start} isn't inside a git repository")
    main = os.path.realpath(lines[1])
    return Path(lines[0]), Path(main[:-len("/.git")] if main.endswith("/.git") else main)


# The commands a worker's Bash runs outside its sandbox (worker.SANDBOX_EXCLUDED, T-472): in an agent
# shell they take config and state from pinned_home's checkout, never the cwd's (T-475).
AGENT_PINNED = ("set", "new")
# The main checkout, as an absolute path, in the environment of every agent dispatch starts
# (runner.run_proc, T-490). An agent can't change it for an exempt `ergon set`/`new`: the sandbox runs
# a command that sets a variable (`VAR=… ergon set`, `export …; ergon set`) sandboxed whole, and a Bash
# call's environment doesn't carry over to the next one. It is as trusted as CLAUDECODE, which pinning
# itself rests on (gates.in_agent_shell).
MAIN_CHECKOUT_ENV = "ERGON_MAIN_CHECKOUT"


def pinned_home(start):
    """The main checkout an agent shell's `ergon set`/`new` take config and state from (T-475, T-490):
    MAIN_CHECKOUT_ENV when dispatch set it (its workers, wherever their worktree is), else
    enclosing_main's pick, which refuses when only a `.git` file names it."""
    env = os.environ.get(MAIN_CHECKOUT_ENV)
    if env:
        if not os.path.isabs(env):
            raise NotConfigured(f"refused: ${MAIN_CHECKOUT_ENV} must be an absolute path, got {env!r}")
        return Path(env).resolve()
    return enclosing_main(start)


def enclosing_main(start):
    """The main checkout of the outermost git checkout around `start` (T-475): where an undispatched
    agent shell's `ergon set`/`new` read config and state (pinned_home), since a worker can write any
    file in its worktree (its .ergon/config.toml, its `.git` file, a repo it nests there) but nothing above it.

    The walk asks git, and git reads the `.git` file of the checkout it starts in, which the worker
    can rewrite: a gitdir whose core.worktree names another directory moves the walk there, even from
    a worktree inside its main checkout. So it refuses (NotConfigured, T-490) when the outermost
    checkout is a linked worktree, whose main checkout only its `.git` file names: a worktree outside
    its main checkout (`git worktree add ../x`), or a rewritten `.git` file.

    Invariants: from a task worktree inside the main checkout (the default .ergon/worktrees) or a
    repo nested in one, with its `.git` file as git wrote it, the walk ends at the main checkout
    itself. Not covered, which is why dispatch sets MAIN_CHECKOUT_ENV for its workers: a `.git`
    file that git can't read stops the walk below the main checkout, at a repo the worker nested
    there; a `.git` file replaced by a repository makes a worktree outside its main checkout a main
    checkout of its own. A project inside another git checkout (a git-tracked home) takes that outer
    checkout's config, so a set/new there needs one or a human shell."""
    repo, home = git_toplevels(start)
    while repo.parent != repo:
        up = git_run(["-C", str(repo.parent), "rev-parse", "--show-toplevel"],
                            capture_output=True, text=True)
        if up.returncode:
            break
        repo, home = git_toplevels(repo.parent)
    if repo.resolve() != home.resolve():
        raise NotConfigured(f"refused: in an agent shell `ergon set`/`ergon new` find the main checkout from the "
                            f"outermost checkout around {start}, and that is a worktree ({repo}) whose main checkout "
                            f"only its `.git` file names, a file a worker can write. Run it from the main checkout, "
                            f"or from a human shell")
    return home


def configure(start=None, need_config=True, pin=False):
    """Point every module-level path at the project around `start` (default: the cwd).

    REPO is the checkout we're in (an epic or task worktree, possibly): repo content (map
    cards, the log, worker rules) is read there, and its branch is what `set` checks. HOME is
    the main checkout: task state, worktrees, run logs and companion checkouts live there, so
    every worktree shares one set of task files. Config paths resolve the same way.

    pin (an agent shell's AGENT_PINNED command, T-475): HOME is pinned_home's and only its config
    counts, so a worktree's or a nested repo's .ergon/config.toml, or its `.git` file (T-490), can't send
    the command's writes elsewhere. With no config there (an epic branch still adopting ergon) it
    refuses: a human runs it."""
    global REPO, HOME, CFG, PROVIDERS, TIER_SETTINGS, MODELS, HELPERS, STATE, ITEMS, EPICS, LOCK, RUNS, WORKTREES, AGENT_DIRS, MAIN, MAP, LOG, \
        RETIRED_FILE, WORKER_RULES, CONCEPTS, POLICIES, COMPANIONS, NESTED_SKIP, GITLINKS, TASK_FILE, TASK_DIR_IN_CMD, STATE_DIR_IN_CMD, RUNS_PATH, RUNS_IN_CMD, REVIEW, ACCEPT, EVIDENCE, \
        REVIEW_ROUNDS, VERIFY_ROUNDS, CONFLICT_ROUNDS, REMERGE_ROUNDS, OVERLAP, TOUCHES_LIMIT, RESUME_SECS, RESUME_TOKENS, CODEX_COMPACT_TOKENS, SHARED, SIGNING, TWO_PERSON, JOURNAL, LEARN, DIAGNOSE, PREP, \
        FOLLOW_UP_DEPTH, FOLLOW_UPS, FOLLOW_UPS_DEFAULT, BUDGET_CAP, BUDGET_CALL, BUDGET_ERROR, STANDING, GATE_FILES, SUPPRESS, REPROS, TESTS, PROVE_TIERS, GATE_JOBS
    start = Path(start or os.getcwd()).resolve()
    REPO, HOME = git_toplevels(start)
    if pin:
        HOME = pinned_home(start)
    # Invariant (T-918): the main checkout alone decides whether a project has the old layout. A worktree on
    # an older branch can still hold the old config. Ergon ignores it there and reads the main checkout's.
    if (HOME / OLD_CONFIG_FILE).exists() and not (HOME / CONFIG_FILE).exists():
        raise old_layout(HOME, f"A human must move the project first, with `python3 {MOVE_SCRIPT} {HOME}` "
                               f"in the ergon repo (docs/install.md)")
    if pin:
        path = HOME / CONFIG_FILE
        if not path.exists():
            raise NotConfigured(f"refused: in an agent shell `ergon set`/`ergon new` read their config only from the "
                                f"main checkout ({HOME}), which has no {CONFIG_FILE}; a worktree's own config is one "
                                f"a worker can write. Run it from a human shell")
        if (REPO / CONFIG_FILE).exists() and (REPO / CONFIG_FILE).read_bytes() != path.read_bytes():
            warn_once(f"in an agent shell this command reads {path}, not {REPO / CONFIG_FILE}")
    else:
        # This checkout's config wins: it's tracked, so an epic branch that adds or changes it
        # (adopting ergon, say) works before it merges. A worktree cut from a base that predates
        # the config falls back to the main checkout's.
        path = next((p for p in (REPO / CONFIG_FILE, HOME / CONFIG_FILE) if p.exists()), HOME / CONFIG_FILE)
    if not path.exists():
        if need_config:
            raise NotConfigured(f"no {CONFIG_FILE} in {HOME}: run `ergon init` there")
        CFG = {}
    else:
        CFG = read_config(path)
    PROVIDERS = provider_list(CFG.get("providers"))
    TIER_SETTINGS = tier_settings(CFG.get("tiers", {}), PROVIDERS)
    MODELS = model_settings(CFG.get("models", {}))
    HELPERS = helper_settings(CFG.get("helpers", {}))
    opt = lambda k: CFG.get(k) or None
    STATE = HOME / ergon_path("state", CFG.get("state", ERGON_PATHS["state"]))
    ITEMS = STATE / "items"  # tasks with no epic
    EPICS = STATE / "epics"  # one folder per epic: <E-NNN-slug>/EPIC.md and its T-NNN-*.md
    # Held while reading-then-writing task files or moving branches, so that several dispatch
    # runs and sessions (one per epic, say) can work at once. Gitignored with items/.
    LOCK = ITEMS / ".lock"
    RUNS = STATE / "runs"  # dispatch: worker logs
    WORKTREES = HOME / ergon_path("worktrees", CFG.get("worktrees", ERGON_PATHS["worktrees"]))  # <ID> per task, E-NNN per epic
    # Invariant: state and worktrees live inside the main checkout's .ergon/ (state_rel below, and the
    # hook patterns built from it, are relative to HOME), once symlinks are resolved too.
    for key, p in (("state", STATE), ("worktrees", WORKTREES)):
        if not p.resolve().is_relative_to(HOME.resolve() / ".ergon"):
            raise BadConfig(f"{CONFIG_FILE}: {key} must be a path inside .ergon/, and {p} leads to {p.resolve()}")
    AGENT_DIRS = (HOME / ".ergon" / "agents", PLUGIN_AGENTS)
    MAIN = CFG.get("trunk", "main")
    MAP = REPO / opt("map") if opt("map") else None
    LOG = opt("log")  # a path relative to the repo, e.g. TODO.md
    RETIRED_FILE = REPO / ergon_path("retired", opt("retired")) if opt("retired") else None
    WORKER_RULES = REPO / ergon_path("worker_rules", opt("worker_rules")) if opt("worker_rules") else None
    # The concept map (T-141), tracked repo content like the map cards. Read only by the commands
    # that use it (concepts.load), so a bad map fails `check`, not every command.
    CONCEPTS = REPO / ergon_path("concepts", opt("concepts")) if opt("concepts") else None
    # Settled review findings, written by a human only (the p answer of the interactive review); inlined into prompts.
    POLICIES = HOME / ergon_path("policies", opt("policies")) if opt("policies") else STATE / "policies.md"
    # Worker tiers whose finished branches a reviewer must pass before they land. Opt-in: none
    # by default. After --escalate, either the task's own tier or the one that finished counts.
    REVIEW = CFG.get("review") or []
    REVIEW = [REVIEW] if isinstance(REVIEW, str) else REVIEW
    if isinstance(REVIEW, list):
        REVIEW = [difficulty(x) for x in REVIEW]
    if not isinstance(REVIEW, list) or any(x not in WORKER_TIERS for x in REVIEW):
        raise NotConfigured(f"{CONFIG_FILE}: review lists worker tiers to review, from {WORKER_TIERS}")
    # A review fail goes back to the worker this many times before the task blocks (T-026). The
    # worker's own session is resumed while its prompt cache is likely alive (an hour's TTL less
    # a margin) and its context is light; otherwise a fresh worker gets the findings.
    def count(key, default):
        v = CFG.get(key, default)
        if isinstance(v, bool) or not isinstance(v, int) or v < 0:
            raise NotConfigured(f"{CONFIG_FILE}: {key} is a whole number, 0 or more")
        return v
    if "verify" in CFG and not isinstance(CFG["verify"], str):
        raise NotConfigured(f"{CONFIG_FILE}: verify is one shell command, a string; join commands with `&&`")
    GATES = CFG.get("gates") or {}
    strings = lambda v: isinstance(v, list) and all(isinstance(x, str) and x.strip() for x in v)
    if not isinstance(GATES, dict) or any(
            k not in ("static", "runtime", "protect", "suppress", "repros", "tests", "prove_tiers", "jobs")
            or not (k == "jobs" or (isinstance(v, str) if k in ("static", "runtime", "repros") else strings(v)))
            for k, v in GATES.items()):
        raise NotConfigured(f"{CONFIG_FILE}: [gates] takes static and runtime, each a shell command, "
                            f"protect, suppress and tests, each a list of patterns, repros, a directory, "
                            f"prove_tiers, a list of worker tiers, and jobs, a whole number")
    # How many gate commands may run at once (T-902): None takes no slot and makes no lock file.
    GATE_JOBS = GATES.get("jobs")
    if GATE_JOBS is not None and (isinstance(GATE_JOBS, bool) or not isinstance(GATE_JOBS, int) or GATE_JOBS < 1):
        raise NotConfigured(f"{CONFIG_FILE}: [gates] jobs is a whole number, 1 or more (got {GATE_JOBS!r})")
    # The weakening check (T-101): gate files a branch may change only where its task's touches:
    # names the file, and markers it may add only there in a harden task (T-118). The config itself
    # is always a gate file.
    GATE_FILES = list(dict.fromkeys([CONFIG_FILE] + [x.strip().strip("/") for x in GATES.get("protect") or []]))
    SUPPRESS = []
    for x in GATES.get("suppress") or []:
        try:
            SUPPRESS.append(re.compile(x))
        except re.error as err:
            raise NotConfigured(f"{CONFIG_FILE}: [gates] suppress {x!r} isn't a regex: {err}")
    # A harden task's reproductions (T-106).
    REPROS = ergon_path("[gates] repros", GATES.get("repros") or ERGON_PATHS["[gates] repros"])
    # The red-on-base proof (T-102): a branch that adds or changes a test file must go red on its
    # base with only those files overlaid. Off without tests; prove_tiers narrows it (an empty list
    # turns it off for every tier).
    TESTS = list(dict.fromkeys(x.strip().strip("/") for x in GATES.get("tests") or []))
    PROVE_TIERS = [difficulty(x) for x in GATES.get("prove_tiers", WORKER_TIERS)]
    if any(x not in WORKER_TIERS for x in PROVE_TIERS):
        raise NotConfigured(f"{CONFIG_FILE}: [gates] prove_tiers lists worker tiers, from {WORKER_TIERS}")
    REVIEW_ROUNDS = count("review_rounds", 2)
    VERIFY_ROUNDS = count("verify_rounds", 2)  # a red verify goes back to the worker this many times (T-027)
    CONFLICT_ROUNDS = count("conflict_rounds", 1)  # a branch that conflicts with its base goes back to its worker (T-095)
    # A finished branch whose base moved cleanly gets it merged in, and its gates rerun on the merge,
    # up to this many passes (T-196); then the task blocks, saying the base kept moving.
    REMERGE_ROUNDS = count("remerge_rounds", 3)
    # How many running tasks may share a touches: path (T-197). 1: none, as before. Tasks with no
    # touches:, a shared gate file or reproduction, or different bases are held whatever this is.
    OVERLAP = count("overlap", 1)
    if OVERLAP < 1:
        raise NotConfigured(f"{CONFIG_FILE}: overlap is a whole number, 1 or more")
    TOUCHES_LIMIT = count("touches_limit", 10)  # T-770: `check` and `review` warn above this many touches: entries
    RESUME_SECS = count("review_resume_secs", 3300)
    RESUME_TOKENS = count("review_resume_tokens", 80000)
    CODEX_COMPACT_TOKENS = count("codex_compact_tokens", 150000)  # T-769; 0 turns Codex auto-compaction back to its default
    # How many FOUND follow-ups deep a non-feature follow-up is approved by inheritance (T-136);
    # 0 turns that off. tasks.decide_inheritance has the rule.
    FOLLOW_UP_DEPTH = count("follow_up_depth", 3)
    FOLLOW_UPS = count("follow_ups", 10)  # auto-approved follow-ups one dispatch run works (T-137)
    # T-498: the `follow_ups:` list tasks.preset_follow_ups writes into each new feature task. It only
    # presets what is written: the field in the signed digest is what delegates, so a human who edits
    # it before approving gets what they signed. Unset or [] writes nothing. Only the categories a
    # follow-up can inherit approval in (tasks.AUTO_CATEGORIES), so a preset never writes what `check`
    # flags. The guard refuses an agent's edit of this file, and an agent shell's `ergon new` reads
    # the main checkout's (pinned_home), so only a human sets it.
    FOLLOW_UPS_DEFAULT = CFG.get("follow_ups_default") or []
    if not isinstance(FOLLOW_UPS_DEFAULT, list) or any(
            not isinstance(x, str) or x.strip() not in _tasks.AUTO_CATEGORIES for x in FOLLOW_UPS_DEFAULT):
        raise NotConfigured(f"{CONFIG_FILE}: follow_ups_default lists the categories a new feature task's "
                            f"follow-ups may inherit its approval in (`follow_ups:`), from "
                            f"{list(_tasks.AUTO_CATEGORIES)}; got {CFG.get('follow_ups_default')!r}")
    FOLLOW_UPS_DEFAULT = list(dict.fromkeys(x.strip() for x in FOLLOW_UPS_DEFAULT))
    JOURNAL = CFG.get("journal", True)  # write an epic's journal entry (`ergon journal`) when it finishes
    if not isinstance(JOURNAL, bool):
        raise NotConfigured(f"{CONFIG_FILE}: journal is true or false")
    LEARN = CFG.get("learn", False)  # dispatch runs `ergon learn` when new incidents wait (T-107)
    if not isinstance(LEARN, bool):
        raise NotConfigured(f"{CONFIG_FILE}: learn is true or false")
    # dispatch diagnoses each block in a --jobs slot (T-337), and then files no human task for a
    # worker's RESULT: blocked: the diagnosis's replan does. On unless set false, as the blocked
    # view (tasks.blocked_view) reads it too.
    DIAGNOSE = CFG.get("diagnose", True)
    if not isinstance(DIAGNOSE, bool):
        raise NotConfigured(f"{CONFIG_FILE}: diagnose is true or false")
    PREP = CFG.get("prep", list(PREP_STEPS))  # the steps `ergon prep` runs (T-327); [] turns it off
    if not isinstance(PREP, list) or any(x not in PREP_STEPS for x in PREP):
        raise NotConfigured(f"{CONFIG_FILE}: prep is a list of steps from {list(PREP_STEPS)}")
    BUDGET_ERROR = None
    STANDING = standing(CFG.get("standing"))
    try:
        if STANDING["budget"] is not None:
            STANDING["budget"] = budget_cap(STANDING["budget"], "[standing].budget")
        BUDGET_CAP = budget_cap(CFG.get("budget_cap"))
        BUDGET_CALL = budget_cap(CFG["budget_call"], "budget_call") if "budget_call" in CFG else None
        if BUDGET_CALL is not None:
            BUDGET_CAP = min(BUDGET_CAP, BUDGET_CALL) if "budget_cap" in CFG else BUDGET_CALL
    except NotConfigured as err:
        BUDGET_ERROR = str(err)
        BUDGET_CAP, BUDGET_CALL = 0.0, None
        STANDING["budget"] = None
    COMPANIONS = []
    for c in CFG.get("companion") or []:
        if not c.get("path"):
            raise NotConfigured(f"{CONFIG_FILE}: every [[companion]] needs a path")
        name = c.get("name") or c["path"]
        COMPANIONS.append({
            "name": name, "path": HOME / c["path"], "rel": c["path"].strip("/"),
            "trunk": c.get("trunk", "main"),
            "touches": tuple(t.strip("/") for t in c.get("touches") or [name, c["path"]]),
            "forbid_ids": bool(c.get("forbid_tracker_ids", False)), "policy": c.get("policy", ""),
            "gitlink": False})
    # Nested repos (T-370): each gitlink in the main checkout's index is a companion too, with no
    # config: name, path and touches its path, trunk the branch its checkout is on, tracker IDs
    # allowed. A [[companion]] at a gitlink's path keeps its own settings. nested_skip opts paths
    # out, and a gitlink with no checkout, or one on no branch, isn't a companion either. GITLINKS
    # maps every gitlink path to None (a companion: dispatchable) or why not: "skip", "missing" or
    # "detached". A gitlink companion has "gitlink": True, so dispatch also moves the parent's pointer.
    skip = CFG.get("nested_skip") or []
    if not strings(skip):
        raise NotConfigured(f"{CONFIG_FILE}: nested_skip is a list of nested repo paths")
    NESTED_SKIP = [x.strip().strip("/") for x in skip]
    GITLINKS = {}
    listed = {c["rel"]: c for c in COMPANIONS}
    for g in gitlink_paths(HOME):
        if g in listed:
            listed[g]["gitlink"], GITLINKS[g] = True, None
            continue
        if g in NESTED_SKIP:
            GITLINKS[g] = "skip"
        elif not (HOME / g / ".git").exists():
            GITLINKS[g] = "missing"
        elif not (trunk := checkout_branch(HOME / g)):
            GITLINKS[g] = "detached"
        else:
            GITLINKS[g] = None
            COMPANIONS.append({"name": g, "path": HOME / g, "rel": g, "trunk": trunk, "touches": (g,),
                               "forbid_ids": False, "policy": "", "gitlink": True})
    # Opt-in shared task state (docs/shared-state.md): <state>/ becomes a git worktree of an
    # orphan branch that `ergon sync` fetches, merges and pushes. None: state is local-only, and
    # nothing touches git for it.
    #
    # T-073: [shared] and [[two_person]] turn approval checks on, so they are read from the config
    # on the trunk as last fetched from the remote (refs/ergon/trunk), like the approvers file, not
    # from the working tree. Invariants:
    # - the working tree's [shared] only bootstraps: it names the remote for the first fetch, and
    #   counts while the fetched trunk has no [shared] (a project turning shared mode on);
    # - once the fetched trunk has [shared], its [shared] and [[two_person]] are the ones used,
    #   whatever the working tree says; a difference is warned about, never obeyed;
    # - a clone whose <state>/ is joined to the fetched [shared] branch stays in shared mode when
    #   the working tree has lost [shared] (it never drops to unsigned local mode); a clone that
    #   isn't joined has no shared state to verify against and reads its working tree as before;
    # - T-485: a clone that has run in shared mode as the fetched trunk has it keeps a marker in its
    #   git dir (shared_marker, above), and stays in shared mode while it is there, joined or not, and
    #   with refs/ergon/trunk gone too (then from the marker's [shared] and [[two_person]]).
    # Leaving shared mode is removing [shared] from the trunk upstream, then syncing.
    SHARED = None
    sh, rules_cfg = CFG.get("shared"), CFG
    marker = shared_marker()
    fetched = fetched_config() if (STATE / ".git").exists() or sh is not None or marker else {}
    if fetched.get("shared") is not None:
        on_trunk = f"{CONFIG_FILE} on {MAIN} as last fetched"
        SHARED = shared_table(fetched["shared"], on_trunk, refetch())
        from . import shared as _shared
        joined = _shared.joined()
        if sh is None and not joined and marker is None:
            SHARED = None  # never in shared mode here: local mode, as the working tree says
        else:
            rules_cfg = fetched
            remember_shared(fetched)
            where = f"{MAIN} on {SHARED['remote']}"
            if sh is None:
                why = (f"{STATE.relative_to(HOME).as_posix()}/ is joined to {SHARED['branch']}" if joined else
                       "this clone has synced in shared mode")
                warn_once(f"{CONFIG_FILE} has no [shared], but {why}: "
                          f"staying in shared mode with [shared] and [[two_person]] as {where} has them. "
                          f"Leaving shared mode takes removing [shared] from {where}")
            else:
                differ = [name for key, name in (("shared", "[shared]"), ("two_person", "[[two_person]]"))
                          if CFG.get(key) != fetched.get(key)]
                if differ:
                    warn_once(f"{' and '.join(differ)} in {CONFIG_FILE} {'differs' if len(differ) == 1 else 'differ'} "
                              f"from {where} as last fetched; "
                              f"using {where}'s. A change counts once it is merged there")
    elif marker and not fetched:
        # refs/ergon/trunk is gone (or its config can't be read): stay shared, as last remembered.
        # No trunk means no approvers file, so nothing verifies until `ergon sync` fetches it again.
        SHARED, rules_cfg = shared_table(marker["shared"], str(marker_path()), refetch()), marker
        warn_once(f"this clone has synced in shared mode, but {MAIN} as last fetched from {SHARED['remote']} "
                  f"(refs/ergon/trunk) is missing: staying in shared mode, and no approval verifies until "
                  f"`ergon sync` fetches it again")
    else:
        if marker:  # the fetched trunk parses and has no [shared]: shared mode was turned off upstream
            forget_shared()
        if sh is not None:
            SHARED = shared_table(sh, CONFIG_FILE)
    # Opt-in signed approvals in local mode (T-210): approving writes a detached SSH signature over
    # `<ID> sha256:<digest>` lines into <state>/approvals/, and an approval counts only if one from a
    # key in the approvers file, as committed on the trunk, covers the brief as it is now. The
    # approvers file becomes a gate file, so a dispatched branch can't change it unless its approved
    # touches: names it. Once the trunk's committed config has [signing], that table is the one
    # that counts: deleting or repointing it in the working tree changes nothing, so turning it off
    # takes a commit to the trunk, as changing the approvers file does.
    SIGNING = None
    sg = None if SHARED is not None else committed_signing()
    where = CONFIG_FILE if sg is None else f"{CONFIG_FILE} on {MAIN}"
    sg = CFG.get("signing") if sg is None else sg
    if sg is not None:
        if not isinstance(sg, dict) or any(k != "approvers" for k in sg):
            raise NotConfigured(f"{CONFIG_FILE}: [signing] takes approvers, a path in the repo")
        if SHARED is not None:
            # T-889: two tables would be two sources of approval, so this stays an error; it says the fix
            raise NotConfigured(f"{CONFIG_FILE}: [signing] is for local mode; with [shared] approvals are "
                                f"always signed, against [shared] approvers. Remove the [signing] table "
                                f"from {CONFIG_FILE} to use shared mode")
        name = "[signing] approvers"
        path = ergon_path(name, sg.get("approvers", ERGON_PATHS[name]), where)
        SIGNING = {"approvers": path}
        GATE_FILES = list(dict.fromkeys(GATE_FILES + [path]))
    PROTECT.clear()
    for n, pr in enumerate(CFG.get("protect") or [], 1):
        pr["min_tier"] = difficulty(pr.get("min_tier"))
        if pr["min_tier"] not in _tasks.TIERS or not pr.get("touches"):
            raise NotConfigured(f"{CONFIG_FILE}: [[protect]] #{n} needs touches and a min_tier in {_tasks.TIERS}")
        PROTECT.append({"touches": [str(x).strip("/") for x in pr["touches"]],
                        "min_tier": pr["min_tier"], "note": pr.get("note", "")})
    def match_rules(key, allowed, cfg=CFG):
        """[[key]] rules as {tiers, touches}: each needs tiers (from `allowed`) and/or touches."""
        out = []
        for n, rule in enumerate(cfg.get(key) or [], 1):
            if not isinstance(rule, dict):
                raise NotConfigured(f"{CONFIG_FILE}: {key} must be a [[{key}]] table")
            tiers, touches = rule.get("tiers") or [], rule.get("touches") or []
            tiers = [tiers] if isinstance(tiers, str) else tiers
            if isinstance(tiers, list):
                tiers = [difficulty(x) for x in tiers]
            touches = [touches] if isinstance(touches, str) else touches
            if (not (tiers or touches) or not isinstance(tiers, list) or not isinstance(touches, list)
                    or any(x not in allowed for x in tiers)):
                raise NotConfigured(f"{CONFIG_FILE}: [[{key}]] #{n} needs tiers (from {allowed}) and/or touches")
            out.append({"tiers": list(tiers), "touches": [str(x).strip("/") for x in touches]})
            if key == "two_person":  # T-895: how many different approvers; it can only raise the count
                signers = rule.get("signers", 2)
                if isinstance(signers, bool) or not isinstance(signers, int) or signers < 2:
                    raise NotConfigured(f"{CONFIG_FILE}: [[two_person]] #{n} signers must be a whole number, "
                                        f"2 or more, not {signers!r}")
                out[-1]["signers"] = signers
        return out
    ACCEPT = match_rules("accept", WORKER_TIERS)
    EVIDENCE = match_rules("evidence", WORKER_TIERS)
    # The two-person rule (docs/shared-state.md) counts verified approvals from distinct
    # principals in the approvers file, which only shared mode has. Without [shared] it would
    # silently mean nothing, so it is an error instead.
    TWO_PERSON = match_rules("two_person", _tasks.TIERS, rules_cfg)  # the fetched trunk's, as above (T-073)
    if TWO_PERSON and SHARED is None:
        raise NotConfigured(f"{CONFIG_FILE}: [[two_person]] needs [shared]: it counts signed approvals from "
                            f"different approvers, and only shared mode signs and verifies approvals")
    state_rel = re.escape(STATE.relative_to(HOME).as_posix())
    TASK_FILE = re.compile(rf"(?:^|/){state_rel}/(items/[^/\s]+|epics/[^/\s]+/(EPIC|T-[^/\s]+))\.md$")
    TASK_DIR_IN_CMD = re.compile(rf"(?:^|[\s/\"'=]){state_rel}/(items|epics|approvals)\b")
    # The state folder itself, as a whole word: a recursive find, grep -rl or rsync reaches the task files
    # through it (`grep -rl x .ergon/tasks | xargs sed -i`, T-529). Matched against each word of a command and each
    # word joined to the directories it may run in (gates.names_outside_data), so `cd .ergon/tasks && ... .` too.
    STATE_DIR_IN_CMD = re.compile(rf"(?:^|[/=]){state_rel}/?$")
    # Run logs and history.jsonl: written by dispatch and the CLI only, never by an agent's tool call.
    RUNS_PATH = re.compile(rf"(?:^|/){state_rel}/runs(?:/|$)")
    RUNS_IN_CMD = re.compile(rf"(?:^|[\s/\"'=]){state_rel}/runs\b|\bhistory\.jsonl\b")
