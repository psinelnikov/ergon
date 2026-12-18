"""`ergon dispatch --unit launchd|systemd [--write]`: a login unit for --standing (T-333)."""
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

from . import config as _config
from . import gates as _gates
from . import standing as _standing


# ---------- `ergon dispatch --unit launchd|systemd [--write]`: a login unit for --standing (T-333) ----------
# It prints (or, with --write, saves) a user unit that runs `dispatch --standing --foreground` in this
# checkout at login; the service manager detaches it and restarts it after a failure. Invariants:
# - It never loads, enables or starts anything: that stays a person's step (README, SKILL.md).
#   unit_revive only *starts again* a unit a person already loaded (T-467).
# - The unit names this checkout (WorkingDirectory) and the absolute ergon being run, and carries
#   this shell's PATH, since a login service's PATH has no `claude` or `git` from ~/.local or brew.
# - Its name carries a hash of the checkout's path, so units for two checkouts never overwrite each
#   other, and --write replaces only this checkout's unit (it says when it replaced one).
# - A stop from the service manager is a --stop: SIGINT (systemd's KillSignal; launchd's SIGTERM is
#   taken as one in the foreground supervisor), with time for running workers to finish.
UNIT_STOP_SECS = 600  # how long a service manager's stop waits for running workers before it kills them
UNIT_THROTTLE_SECS = 60  # the service manager's wait before a restart


def unit_ergon_argv(argv0=None):
    """The absolute command that runs this ergon: the `ergon` script being run, or else this package
    run by this Python (`python -m ergon`, `python path/to/ergon/`)."""
    p = Path(argv0 if argv0 is not None else sys.argv[0])
    if p.name == "ergon" and p.is_file() and os.access(p, os.X_OK):
        return [str(p.resolve())]
    return _standing._ergon_argv()


def unit_names():
    """(launchd label, systemd unit file name) for this checkout."""
    import hashlib
    slug = re.sub(r"[^A-Za-z0-9]+", "-", _config.HOME.name).strip("-").lower() or "checkout"
    tag = f"{slug}-{hashlib.sha1(str(_config.HOME).encode()).hexdigest()[:8]}"
    return f"dev.ergon.dispatch.{tag}", f"ergon-dispatch-{tag}.service"


def unit_path(kind):
    """Where the person's service manager looks for a user unit of `kind`."""
    label, service = unit_names()
    if kind == "launchd":
        return Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "systemd" / "user" / service


def unit_log():
    """The service manager's own log for the unit: what is printed before the dispatch log opens
    (a refusal, a missing claude). The dispatch itself logs to <state>/runs/dispatch-<time>.log."""
    return _config.RUNS / "dispatch" / "service.log"


def _systemd_quote(arg):
    """One ExecStart= word: specifiers (%) and variables ($) escaped, quoted when it needs it."""
    arg = arg.replace("%", "%%").replace("$", "$$")
    if re.fullmatch(r"[A-Za-z0-9_@%+=:,./-]+", arg):
        return arg
    return '"' + arg.replace("\\", "\\\\").replace('"', '\\"') + '"'


def unit_text(kind, argv0=None):
    """The user unit of `kind` (launchd or systemd) that runs this checkout's standing dispatch."""
    cmd = unit_ergon_argv(argv0) + ["dispatch", "--standing", "--foreground"]
    home, log, path = str(_config.HOME), str(unit_log()), os.environ.get("PATH", "/usr/bin:/bin")
    label, _ = unit_names()
    if kind == "launchd":
        import plistlib
        return plistlib.dumps({
            "Label": label,
            "ProgramArguments": cmd,
            "WorkingDirectory": home,
            "EnvironmentVariables": {"PATH": path},
            "RunAtLoad": True,
            "KeepAlive": {"SuccessfulExit": False},  # restart unless it exited 0 (a --stop)
            "ThrottleInterval": UNIT_THROTTLE_SECS,
            "ExitTimeOut": UNIT_STOP_SECS,
            "StandardOutPath": log,
            "StandardErrorPath": log,
        }).decode()
    q = _systemd_quote
    return "\n".join([
        "[Unit]",
        f"Description=ergon standing dispatch for {home.replace('%', '%%')}",
        "",
        "[Service]",
        "Type=simple",
        f"WorkingDirectory={home.replace('%', '%%')}",  # a path: specifiers only, no quoting
        f"ExecStart={' '.join(q(a) for a in cmd)}",
        'Environment="PATH=' + path.replace("%", "%%").replace("\\", "\\\\").replace('"', '\\"') + '"',
        "Restart=on-failure",  # not after a --stop, which exits 0
        f"RestartSec={UNIT_THROTTLE_SECS}",
        "KillMode=mixed",  # the stop signal to the supervisor only; it lets running workers finish
        "KillSignal=SIGINT",  # what --stop sends
        f"TimeoutStopSec={UNIT_STOP_SECS}",
        f"StandardOutput=append:{log.replace('%', '%%')}",
        f"StandardError=append:{log.replace('%', '%%')}",
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ])


def unit_install_steps(kind, path):
    """The person's steps after the unit is saved at `path`, as shell lines."""
    qp = shlex.quote(str(path))
    if kind == "launchd":
        return [f"launchctl bootstrap gui/$(id -u) {qp}   # load it: it starts now and at each login",
                f"launchctl bootout gui/$(id -u) {qp}     # unload it (stops it, as --stop does)"]
    name = path.name
    return ["systemctl --user daemon-reload",
            f"systemctl --user enable --now {name}   # start it now and at each login",
            f"systemctl --user disable --now {name}  # stop it (as --stop does) and drop it from login",
            "loginctl enable-linger \"$USER\"          # optional: start it at boot, before you log in"]


def unit(args):
    """`ergon dispatch --unit launchd|systemd [--write]`: print the unit, or save it unloaded."""
    kind = args.unit
    if _config.REPO != _config.HOME:
        raise SystemExit(f"run dispatch --unit from the main checkout ({_config.HOME})")
    text, path = unit_text(kind), unit_path(kind)
    unit_log().parent.mkdir(parents=True, exist_ok=True)  # the service manager opens its log, but makes no folders
    if not args.write:
        sys.stdout.write(text)
        sys.stdout.flush()
        print(f"# save it as {path}, then:\n" + "\n".join(f"#   {s}" for s in unit_install_steps(kind, path)),
              file=sys.stderr)
        return
    if _gates.in_agent_shell():
        raise SystemExit("refused: running inside an agent shell. A person saves a login unit in their home folder.")
    path.parent.mkdir(parents=True, exist_ok=True)
    old = path.read_text() if path.exists() else None
    path.write_text(text)
    said = "unchanged" if old == text else "replaced" if old is not None else "wrote"
    print(f"{said} {path} (not loaded: ergon never loads or starts it). To run it:\n"
          + "\n".join(f"  {s}" for s in unit_install_steps(kind, path))
          + ("\n  a loaded unit keeps its old copy until you unload and load it again" if said == "replaced" else ""))


def _manager(kind):
    """The (name, is-it-loaded command, start command) of this platform's service manager for this
    checkout's unit: launchd's label in the gui domain, or the systemd user unit."""
    label, service = unit_names()
    if kind == "launchd":
        t = f"gui/{os.getuid()}/{label}"
        return label, ["launchctl", "print", t], ["launchctl", "kickstart", t]
    return service, ["systemctl", "--user", "is-enabled", "--quiet", service], \
        ["systemctl", "--user", "start", service]


def unit_revive(args):
    """T-467: a person's `ergon dispatch` run, in any checkout, leaves a set-up login unit on. A
    --stop or a clean exit is a SuccessfulExit the service manager won't restart, so when the unit
    is loaded but its standing dispatch is off the run starts it again: --stop holds until the
    next `ergon dispatch`, not until the next login. Loading still stays a person's step: a
    written-but-never-loaded (or booted-out) unit stays off. A dry run only reads, and an agent
    shell never starts unattended spend."""
    try:
        if args.dry_run or _gates.in_agent_shell() or _standing.standing_holder() is not None:
            return
        kind = "launchd" if sys.platform == "darwin" else "systemd"
        mgr = _manager(kind) if unit_path(kind).exists() else None
        if mgr is None:
            return
        name, is_loaded, start = mgr
        if subprocess.run(is_loaded, capture_output=True, timeout=10).returncode:
            return
        if subprocess.run(start, capture_output=True, timeout=30).returncode:
            print(f"  warning: the login service {name} wouldn't start back up", file=sys.stderr,
                  flush=True)
        else:
            print(f"  login service {name} is back on: a standing dispatch starts; `ergon dispatch "
                  f"--status` says what it does, `ergon dispatch --stop` stops it", flush=True)
    except Exception:  # noqa: BLE001 - a revive that fails never changes how the run ended
        pass


# The argparse defaults of dispatch's run-shaping flags (cli.py): any of them changed makes the
# invocation a custom run, which goes in the foreground rather than through the login service.
_RUN_SHAPING = {"tier": None, "epic": None, "ids": None, "max": None, "jobs": None,
                "permission_mode": "auto", "timeout": 60, "budget": None, "budget_total": None,
                "budget_pct": None, "watch": False, "interval": None, "escalate": False,
                "until_done": 0, "dry_run": False}


def unit_serve(args):
    """T-467: a bare `ergon dispatch` in a checkout whose login unit is set up starts the standing
    dispatch in the service manager, not in this terminal: kickstarted when off, named when already
    running. With run-shaping flags it is a custom run and goes in the foreground instead (the
    service comes back when it ends, via unit_revive); a dry run only reads, and an agent shell
    never starts unattended spend. Returns True when the service answered for the run, False to run
    here. Loading stays a person's step: a saved-but-never-loaded unit doesn't count as set up."""
    if _gates.in_agent_shell() or any(getattr(args, k, d) != d for k, d in _RUN_SHAPING.items()):
        return False
    try:
        kind = "launchd" if sys.platform == "darwin" else "systemd"
        path = unit_path(kind)
        mgr = _manager(kind) if path.exists() else None
        if mgr is None:
            return False
        name, is_loaded, start = mgr
        held = _standing.standing_holder()
        if held is not None:
            print(f"a standing dispatch already runs under the login service {name}: "
                  f"pid {held.get('pid')}, log {held.get('log')}; `ergon dispatch --status` says "
                  f"what it does, `ergon dispatch --stop` stops it", flush=True)
            return True
        if subprocess.run(is_loaded, capture_output=True, timeout=10).returncode:
            print(f"  note: a login unit is saved at {path} but not loaded — this run goes in the "
                  f"foreground; loading it (below) makes `ergon dispatch` start the service\n"
                  + "\n".join(f"  {s}" for s in unit_install_steps(kind, path)), flush=True)
            return False
        if subprocess.run(start, capture_output=True, timeout=30).returncode:
            print(f"  warning: the login service {name} didn't start; running in the foreground",
                  file=sys.stderr, flush=True)
            return False
        info = {}
        until = time.time() + 15
        while time.time() < until:
            info = _standing.standing_holder() or {}
            if info.get("pid"):
                break
            time.sleep(0.1)
        if info.get("pid"):
            print(f"the login service {name} started the standing dispatch: pid {info['pid']}, log "
                  f"{info.get('log')}", flush=True)
        else:
            print(f"the login service {name} is starting the standing dispatch", flush=True)
        print("  `ergon dispatch --status` says what it does, `ergon dispatch --stop` stops it",
              flush=True)
        return True
    except Exception:  # noqa: BLE001 - a service manager that can't be asked means a foreground run
        return False
