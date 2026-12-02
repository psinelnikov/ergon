"""Keep-awake and low battery (T-400)."""
import os
import re
import shutil
import signal
import subprocess
from pathlib import Path


# ---------- keep-awake and low battery (T-400) ----------
# Every dispatch run (plain, --watch, standing) holds the device awake exactly while its loop has
# running slots (tasks, breakdowns, learn, prep, diagnose). The hold is a helper process bound to the
# loop's pid, so it never outlives the loop: caffeinate -w exits when the pid dies; on Linux GNU tail
# --pid does, and systemd-inhibit drops its lock when its child exits. The helper runs in a session of
# its own, so ending it is one killpg and kill_workers() never reaches it. The tool is picked by what
# is on PATH (caffeinate first), not by sys.platform: a platform with neither runs without a hold.
WAKE_WHY = "ergon dispatch has workers running"


def wake_cmd(pid):
    """The argv that holds the device awake until `pid` dies, or None where no tool for it exists."""
    caf, inhibit, tail = shutil.which("caffeinate"), shutil.which("systemd-inhibit"), shutil.which("tail")
    if caf:
        return [caf, "-i", "-s", "-w", str(pid)]
    if inhibit and tail:
        return [inhibit, "--what=sleep:idle", "--who=ergon", f"--why={WAKE_WHY}",
                "--", tail, "-f", "/dev/null", f"--pid={pid}"]
    return None


class WakeHold:
    """The keep-awake helper of one dispatch loop. want(True) starts it if it isn't up, want(False)
    and release() end it. Invariant: at most one helper per loop, and none once release() returns.
    A helper that couldn't start, or exited on its own (refused a lock), isn't retried this run."""

    def __init__(self, pid=None):
        self.cmd = wake_cmd(os.getpid() if pid is None else pid)
        self.proc, self.said = None, False

    def want(self, on):
        if on and self.proc is None and self.cmd:
            try:
                self.proc = subprocess.Popen(self.cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                             stderr=subprocess.DEVNULL, start_new_session=True)
            except OSError:
                self.cmd = None
                return
            if not self.said:
                print(f"  awake    holding the device awake ({Path(self.cmd[0]).name}) while workers run", flush=True)
                self.said = True
        elif not on and self.proc is not None:
            self.release()

    def release(self):
        p, self.proc = self.proc, None
        if p is None:
            return
        if p.poll() is not None:  # it exited on its own: don't start another one this run
            self.cmd = None
            return
        try:
            os.killpg(p.pid, signal.SIGTERM)
            p.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except OSError:
                pass
            p.wait()


BATTERY_LOW = 20  # percent: discharging below it pauses launches; charging or at it resumes them
POWER_SUPPLY = Path("/sys/class/power_supply")


def battery():
    """(percent, discharging) of the device's battery, or None when none is readable. `pmset -g batt`
    where pmset is on PATH, else the first Battery under POWER_SUPPLY (Linux sysfs)."""
    if shutil.which("pmset"):
        try:
            out = subprocess.run(["pmset", "-g", "batt"], capture_output=True, text=True, timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            return None
        m = re.search(r"(\d+)%;\s*([^;]+);", out)
        if not m:
            return None
        return int(m.group(1)), "'Battery Power'" in out or m.group(2).strip().lower() == "discharging"
    try:
        for d in sorted(POWER_SUPPLY.iterdir()):
            try:
                if (d / "type").read_text().strip() != "Battery":
                    continue
                pct = int((d / "capacity").read_text().strip())
                status = (d / "status").read_text().strip().lower()
            except (OSError, ValueError):
                continue
            return pct, status == "discharging"
    except OSError:
        pass
    return None


def low_battery():
    """The battery's (percent, discharging) when it pauses dispatch (discharging below BATTERY_LOW), else None."""
    b = battery()
    return b if b and b[1] and b[0] < BATTERY_LOW else None


# T-418: under the hold a closed lid keeps the device working and its built-in panel lit, so while
# workers run the lid is polled (ioreg's AppleClamshellState) and a closed one sleeps the display
# (pmset displaysleepnow), re-asserted every DIM_EVERY so a notification or spurious wake can't
# leave it lit. Opening the lid stops it; the panel wakes on user activity as usual. Nothing dims
# while an external display is attached — a closed lid then is clamshell mode, a screen someone is
# watching — nor where the lid can't be read (no ioreg: Linux, a desktop, a garbled reply).
DIM_EVERY = 2  # seconds between lid checks while workers run


def lid_closed():
    """The device's lid is closed: ioreg's AppleClamshellState reads Yes. False on a laptop with
    the lid open, on a desktop (no such key) and wherever ioreg won't say."""
    if not shutil.which("ioreg"):
        return False
    try:
        out = subprocess.run(["ioreg", "-r", "-k", "AppleClamshellState", "-d", "1"],
                             capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return '"AppleClamshellState" = Yes' in out


def external_display():
    """A display that isn't the built-in panel is attached (clamshell mode: a screen someone is
    watching), counted by system_profiler's `Connection Type` lines: anything not Internal. None
    where it can't be told (no system_profiler, or a reply with no Connection Type lines)."""
    if not shutil.which("system_profiler"):
        return None
    try:
        out = subprocess.run(["system_profiler", "SPDisplaysDataType"],
                             capture_output=True, text=True, timeout=15).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    if "Connection Type" not in out:
        return None
    return any("Internal" not in l for l in out.splitlines() if "Connection Type" in l)


def display_sleep():
    """Sleep the displays (`pmset displaysleepnow`), best effort. Any user activity wakes them."""
    if not shutil.which("pmset"):
        return
    try:
        subprocess.run(["pmset", "displaysleepnow"], stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
    except (OSError, subprocess.SubprocessError):
        pass
