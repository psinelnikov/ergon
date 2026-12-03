"""Run the test suite in parallel: one process per core (default_jobs), standard library only.

    python3 tests/run_parallel.py                      # every test, one worker per core
    python3 tests/run_parallel.py -j 4                 # four workers
    python3 tests/run_parallel.py test_dispatch.TestAccept test_serve   # only these
    python3 tests/run_parallel.py -v                   # a line per test with its time

Most tests build a throwaway git repo and drive the real CLI, so each is isolated and they can
run side by side. The runner finds tests as `python3 -m unittest discover -s tests` does, hands
each test id to a pool of worker processes, and prints a unittest-style report: the failures
and errors with their tracebacks, then `Ran N tests` and `OK` or `FAILED (...)`. It exits 1 if
any test fails or errors, if a test module can't be imported, or if a worker dies.

Each test runs on its own, so setUpClass and setUpModule run once per test, not once per class
or module. A test's stdout and stderr are captured and shown only with its failure, as
unittest's --buffer does. The serial run, `python3 -m unittest discover -s tests`, still works
and gives the same results.

Tests start longest first (T-408): each run keeps every test's time in a file in the temp folder
(DURATIONS), and the next run hands out the tests it hasn't timed yet first, then the rest by their
last time, longest first, so no slow test starts near the end while the other workers sit idle.
Without the file the order is discovery order. The order changes only when a test starts, never
what it checks or its result.

Each test also has a time limit (T-432), `--test-timeout` seconds, default TEST_TIMEOUT. A watchdog
in the worker writes the stuck stack to a marker file and kills the worker; the runner reports that
test as an ERROR "timed out after N s" with the stack, and runs the tests that hadn't finished
(other than the timed-out ones) in a fresh pool. So a hung test fails by name and the run still ends.
"""
import argparse
import hashlib
import io
import json
import os
import shutil
import threading
import sys
import tempfile
import time
import unittest
from concurrent.futures import ProcessPoolExecutor, as_completed
from concurrent.futures.process import BrokenProcessPool
import multiprocessing
import concurrent.futures.process as _cfp

TESTS = os.path.dirname(os.path.abspath(__file__))

# T-464: a dispatched worker's Bash runs in Claude Code's sandbox, whose macOS profile refuses the
# sysctl behind os.sysconf("SC_SEM_NSEMS_MAX"). ProcessPoolExecutor's limit check lets only
# AttributeError/ValueError from it through, so the PermissionError would kill the run, although
# the semaphores, queues and spawned processes the pool uses all work there (checked by hand under
# the sandbox). Only that one refusal is waved through; a real limit still raises as before.
try:
    os.sysconf("SC_SEM_NSEMS_MAX")
except PermissionError:
    _cfp._check_system_limits = lambda: None
except (AttributeError, ValueError, OSError):
    pass


DURATIONS = os.path.join(tempfile.gettempdir(), "ergon-test-durations.json")  # test id -> seconds, last run


def read_durations():
    try:
        with open(DURATIONS) as f:
            got = json.load(f)
        return got if isinstance(got, dict) else {}
    except (OSError, ValueError):
        return {}


def write_durations(times):
    """Merge this run's times into DURATIONS (written whole and renamed into place, so a run beside
    this one reads either file, never half of one). Never raises: the file only orders the next run."""
    try:
        merged = {**read_durations(), **times}
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(DURATIONS), prefix=".ergon-test-durations-")
        with os.fdopen(fd, "w") as f:
            json.dump(merged, f)
        os.replace(tmp, DURATIONS)
    except OSError:
        pass


def longest_first(ids, known):
    """`ids` with the ones `known` has no time for first, in discovery order, then the rest, longest
    first (a stable sort, so ties keep discovery order)."""
    return sorted(ids, key=lambda tid: -known.get(tid, float("inf")))


def loader():
    return unittest.TestLoader()


def flatten(suite):
    for t in suite:
        if isinstance(t, unittest.TestSuite):
            yield from flatten(t)
        else:
            yield t


def collect(names):
    """The test cases to run: everything discover finds under tests/, or only the named
    modules, classes and methods (as unittest names them, e.g. test_dispatch.TestAccept)."""
    ld = loader()
    suite = ld.loadTestsFromNames(names) if names else ld.discover(TESTS, top_level_dir=TESTS)
    return list(flatten(suite))  # a module that can't be imported comes back as a _FailedTest


def default_jobs():
    """One worker per core, but on a Mac with efficiency cores, one per performance core and one per two
    efficiency cores (T-417). Each worker drives its own git and ergon processes, so twelve workers on an
    M4 Pro (8 performance + 4 efficiency cores) left the tests that landed on the slower cores at twice their
    solo time: measured 2026-12-02, 12 workers ran the suite in 91-92s with its slowest test at 10.3-11.4s,
    10 workers in 96s with it at 8.7s. Only the number of workers changes, never what a test checks; -j
    still sets it."""
    cores = os.cpu_count() or 1
    if sys.platform == "darwin":
        import subprocess
        try:
            perf, eff = (int(subprocess.run(["sysctl", "-n", f"hw.perflevel{n}.physicalcpu"], capture_output=True,
                                            text=True, timeout=5).stdout) for n in (0, 1))
        except (OSError, ValueError, subprocess.SubprocessError):
            return cores  # no perflevels (an Intel Mac): every core is alike
        if perf > 0 and eff > 0:
            return min(cores, perf + eff // 2)
    return cores


TEST_TIMEOUT = 300  # seconds one test may run before it is reported as timed out


def marker_path(marker_dir, tid):
    return os.path.join(marker_dir, hashlib.sha1(tid.encode()).hexdigest())


def init_worker():
    if TESTS not in sys.path:
        sys.path.insert(0, TESTS)


def run_one(tid, limit=TEST_TIMEOUT, marker_dir=None):
    """Run one test by id in this worker. Returns (id, seconds, problems, counts): problems are
    (kind, test description, traceback) triples, already strings, so they pickle.
    Invariant: if the test is still running after `limit` seconds, the watchdog writes a marker file
    (json: id, stack) for `tid` into `marker_dir` and ends this process; the runner reads the marker."""
    def expire():
        buf = io.StringIO()
        try:
            import traceback
            for tident, frame in sys._current_frames().items():
                buf.write(f"Thread {tident}:\n" + "".join(traceback.format_stack(frame)) + "\n")
            if marker_dir:
                with open(marker_path(marker_dir, tid), "w") as f:
                    json.dump({"id": tid, "stack": buf.getvalue()}, f)
        finally:
            os._exit(1)
    watchdog = threading.Timer(limit, expire)
    watchdog.daemon = True
    watchdog.start()
    try:
        return _run_one(tid)
    finally:
        watchdog.cancel()


def _run_one(tid):
    start = time.time()
    result = unittest.TestResult()
    result.buffer = True
    suite = loader().loadTestsFromName(tid)
    suite.run(result)
    problems = ([("ERROR", str(t), tb) for t, tb in result.errors]
                + [("FAIL", str(t), tb) for t, tb in result.failures]
                + [("UNEXPECTED SUCCESS", str(t), "") for t in result.unexpectedSuccesses])
    counts = {"run": result.testsRun, "skipped": len(result.skipped),
              "expected": len(result.expectedFailures)}
    return tid, time.time() - start, problems, counts


def run_here(test):
    """Run a test in this process: the stand-ins unittest makes for a module it couldn't import,
    whose id names no real test, so a worker couldn't load them by id."""
    result = unittest.TestResult()
    test.run(result)
    return [("ERROR", str(t), tb) for t, tb in result.errors + result.failures]


def main(argv=None):
    ap = argparse.ArgumentParser(description="Run the test suite in parallel (standard library only).")
    ap.add_argument("names", nargs="*", help="test modules, classes or methods, e.g. test_dispatch.TestAccept "
                                              "(default: every test under tests/)")
    ap.add_argument("-j", "--jobs", type=int, default=default_jobs(),
                    help="worker processes (default: one per core, counting two efficiency cores as one, "
                         "%(default)s here)")
    ap.add_argument("-v", "--verbose", action="store_true", help="print each test with its time as it finishes")
    ap.add_argument("--test-timeout", type=float, default=TEST_TIMEOUT, metavar="SECONDS",
                    help="a test running longer than this is reported as an error "
                         "(default: %(default)s)")
    args = ap.parse_args(argv)
    if args.jobs < 1:
        ap.error("--jobs must be at least 1")
    if args.test_timeout <= 0:
        ap.error("--test-timeout must be positive")

    init_worker()
    tests = collect(args.names)
    here = [t for t in tests if isinstance(t, unittest.loader._FailedTest)]
    ids = longest_first([t.id() for t in tests if not isinstance(t, unittest.loader._FailedTest)], read_durations())
    times = {}
    problems = [p for t in here for p in run_here(t)]
    run = len(here)
    skipped = expected = 0
    start = time.time()
    broken = None
    jobs = min(args.jobs, len(ids)) or 1
    print(f"running {len(ids)} tests in {jobs} processes", file=sys.stderr)
    marker_dir = tempfile.mkdtemp(prefix="ergon-test-timeouts-")
    pending = list(ids)
    try:
        while pending and not broken:
            with ProcessPoolExecutor(jobs, mp_context=multiprocessing.get_context("spawn"),
                                     initializer=init_worker) as pool:
                futures = {pool.submit(run_one, tid, args.test_timeout, marker_dir): tid for tid in pending}
                try:
                    for f in as_completed(futures):
                        try:
                            tid, secs, found, counts = f.result()
                        except BrokenProcessPool as e:
                            broken = f"a worker process died while running {futures[f]} (or another test): {e}"
                            break
                        pending.remove(tid)
                        problems += found
                        times[tid] = round(secs, 2)
                        run += counts["run"]
                        skipped += counts["skipped"]
                        expected += counts["expected"]
                        if args.verbose:
                            mark = found[0][0] if found else "ok"
                            print(f"{secs:6.1f}s  {mark:5}  {tid}", file=sys.stderr)
                        elif found:
                            sys.stderr.write({"FAIL": "F", "ERROR": "E"}.get(found[0][0], "u"))
                        else:
                            sys.stderr.write(".")
                        sys.stderr.flush()
                except KeyboardInterrupt:
                    pool.shutdown(wait=False, cancel_futures=True)
                    raise
            # A broken pool with markers is timed-out tests, not a crash: report each by name and go on
            # with the rest in a fresh pool. Without a marker the worker really died: stop, as before.
            stuck = [t for t in pending if os.path.exists(marker_path(marker_dir, t))]
            if broken and stuck:
                for t in stuck:
                    try:
                        with open(marker_path(marker_dir, t)) as mf:
                            stack = json.load(mf)["stack"]
                    except (OSError, ValueError, KeyError):
                        stack = "(stack unavailable)\n"
                    pending.remove(t)
                    run += 1
                    problems.append(("ERROR", t, f"timed out after {args.test_timeout:g} s\n{stack}"))
                    sys.stderr.write("E")
                sys.stderr.flush()
                broken = None
    finally:
        shutil.rmtree(marker_dir, ignore_errors=True)
    took = time.time() - start
    write_durations(times)
    if not args.verbose:
        sys.stderr.write("\n")

    for kind, desc, tb in sorted(problems, key=lambda p: p[1]):
        print(f"{'=' * 70}\n{kind}: {desc}\n{'-' * 70}\n{tb}", file=sys.stderr)
    print(f"{'-' * 70}\nRan {run} test{'' if run == 1 else 's'} in {took:.1f}s "
          f"({jobs} process{'' if jobs == 1 else 'es'})\n", file=sys.stderr)
    counted = [(name, sum(k == kind for k, _, _ in problems))
               for name, kind in (("failures", "FAIL"), ("errors", "ERROR"),
                                  ("unexpected successes", "UNEXPECTED SUCCESS"))]
    bad = [f"{n}={v}" for n, v in counted if v]
    if broken:
        bad.append("a worker died")
        print(broken, file=sys.stderr)
    if not run and not broken:
        bad.append("no tests ran")
    extra = [f"{n}={v}" for n, v in (("skipped", skipped), ("expected failures", expected)) if v]
    if bad:
        print(f"FAILED ({', '.join(bad + extra)})", file=sys.stderr)
        return 1
    print("OK" + (f" ({', '.join(extra)})" if extra else ""), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
