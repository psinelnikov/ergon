"""`ergon dispatch --unit launchd|systemd [--write]`: a login unit for --standing (T-333)."""
import os
import re
import shlex
import sys
from pathlib import Path

from . import config as _config
from . import gates as _gates
from . import standing as _standing


# ---------- `ergon dispatch --unit launchd|systemd [--write]`: a login unit for --standing (T-333) ----------
# It prints (or, with --write, saves) a user unit that runs `dispatch --standing --foreground` in this
# checkout at login; the service manager detaches it and restarts it after a failure. Invariants:
# - It never loads, enables or starts anything: that stays a person's step (README, SKILL.md).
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
