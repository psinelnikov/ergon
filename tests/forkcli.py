"""Run `python3 path/to/ergon <args>` without paying for a new interpreter and its imports each time (T-408).

Most of the suite's time went to starting the CLI: every `self.ergon(...)` and every `self.guard(...)` started
Python and imported the ergon package (about 65-100ms, more on a loaded machine) before doing a few ms of work,
and the guard tests make a hundred such calls each. This module keeps one server process per test process that
has imported `ergon.cli` and nothing else, and forks it once per call: the forked child is a new process that
runs `ergon.cli.main()` with the call's argv, working directory, environment and stdin/stdout/stderr, and its
exit status is the call's return code. The CLI code, its git and claude subprocesses and its files are all
real; only the interpreter start and the imports are shared.

Invariants this relies on (a change to ergon that breaks one would make a test pass here and fail for real):
- Importing ergon reads no environment, argv, clock, cwd or stdin into module state: the server imports it
  under the test process's environment, and each child replaces os.environ before main() reads it. Checked
  by reading the module-level code; `ergon/__main__.py` does only the sys.path fix copied below.
- The server never runs ergon code itself and is single-threaded, so each fork starts from the freshly
  imported state, as a new interpreter would (no configure(), no caches, no threads).
- A child ends as the interpreter does: it joins non-daemon threads, runs atexit handlers, flushes stdio,
  and exits with SystemExit's code (None 0, an int itself, anything else printed and 1) or 1 after an
  uncaught exception's traceback; killed by a signal, the return code is minus the signal, as in subprocess.

Set ERGON_TEST_EXEC=1 to run every call as a real `python3 path/to/ergon` subprocess instead; without
os.fork (Windows) that is what happens anyway. Tests that start ergon with subprocess directly (dispatch
--watch, the entry point itself) still do.
"""
import atexit
import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import threading

ERGON = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ergon")
ENABLED = hasattr(os, "fork") and hasattr(socket, "send_fds") and not os.environ.get("ERGON_TEST_EXEC")

_lock = threading.Lock()
_conn = None  # (socket, server Popen) once started in this process
_HEAD = struct.Struct("!I")


def _recv_exact(sock, n, first=b""):
    buf = first
    while len(buf) < n:
        part = sock.recv(n - len(buf))
        if not part:
            raise EOFError("forkcli: the server closed the connection")
        buf += part
    return buf


def _server():
    global _conn
    if _conn is None or _conn[1].poll() is not None:
        mine, theirs = socket.socketpair()
        proc = subprocess.Popen([sys.executable, os.path.abspath(__file__), str(theirs.fileno())],
                                pass_fds=[theirs.fileno()], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
        theirs.close()
        if _conn is None:
            atexit.register(_stop)
        else:
            _conn[0].close()
        _conn = (mine, proc)
    return _conn[0]


def _stop():
    """At the test process's exit: the server reads the closed socket as its cue to end."""
    if _conn:
        _conn[0].close()
        try:
            _conn[1].wait(10)
        except subprocess.TimeoutExpired:
            _conn[1].kill()
            _conn[1].wait()


def _text(data):
    """Bytes as subprocess.run(text=True) gives them: its encoding, universal newlines."""
    return data.decode(subprocess._text_encoding()).replace("\r\n", "\n").replace("\r", "\n")


def run(args, cwd, env, inp=None):
    """subprocess.run([sys.executable, ERGON, *args], cwd=cwd, env=env, capture_output=True, text=True,
    stdin=DEVNULL or input=inp), through the fork server. Returns a CompletedProcess."""
    argv = [sys.executable, ERGON, *args]
    if not ENABLED:
        stdin = {"stdin": subprocess.DEVNULL} if inp is None else {"input": inp}
        return subprocess.run(argv, cwd=cwd, capture_output=True, text=True, env=env, **stdin)
    with tempfile.TemporaryFile() as fin, tempfile.TemporaryFile() as fout, tempfile.TemporaryFile() as ferr:
        if inp is not None:
            fin.write(inp.encode(subprocess._text_encoding()))
            fin.seek(0)
        with open(os.devnull, "rb") as null:
            src = fin if inp is not None else null
            req = json.dumps({"args": [str(a) for a in args], "cwd": str(cwd),
                              "env": dict(os.environ if env is None else env)}).encode()
            with _lock:
                sock = _server()
                socket.send_fds(sock, [_HEAD.pack(len(req))], [src.fileno(), fout.fileno(), ferr.fileno()])
                sock.sendall(req)
                code = _HEAD.unpack(_recv_exact(sock, _HEAD.size))[0]
        code = code - (1 << 32) if code >= 1 << 31 else code
        fout.seek(0)
        ferr.seek(0)
        return subprocess.CompletedProcess(argv, code, _text(fout.read()), _text(ferr.read()))


# ---------- the server: python3 tests/forkcli.py <socket fd> ----------

def _child(fds, req):
    """In the forked child: become `python3 ERGON <args>` and run it to the end. Never returns."""
    for i, fd in enumerate(fds):
        os.dup2(fd, i)
        os.close(fd)
    code = 1
    try:
        os.chdir(req["cwd"])
        os.environ.clear()
        os.environ.update(req["env"])
        tempfile.tempdir = None  # read $TMPDIR afresh, as a new process would
        import time
        time.tzset()
        sys.argv = [ERGON, *req["args"]]
        from ergon.cli import main
        try:
            main()
            code = 0
        except SystemExit as e:
            if e.code is None:
                code = 0
            elif isinstance(e.code, int):
                code = e.code
            else:
                print(e.code, file=sys.stderr)
                code = 1
        except BaseException:  # noqa: BLE001 - what the interpreter does with an uncaught exception
            sys.excepthook(*sys.exc_info())
            code = 1
        threading._shutdown()  # the interpreter joins non-daemon threads before atexit
        import atexit
        atexit._run_exitfuncs()
    finally:
        for f in (sys.stdout, sys.stderr):
            try:
                f.flush()
            except Exception:  # noqa: BLE001
                pass
        os._exit(code & 0xFF)


def serve(fd):
    sys.path[0] = os.path.dirname(ERGON)  # what ergon/__main__.py does when run as a directory (tests/ was [0])
    import ergon.cli  # noqa: F401 - the imports every child shares
    assert threading.active_count() == 1, "forkcli: importing ergon started a thread, so forking it isn't safe"
    sock = socket.socket(fileno=fd)
    while True:
        try:
            msg, fds, _, _ = socket.recv_fds(sock, _HEAD.size, 3)
        except OSError:
            return
        if not msg:
            return  # the test process is gone
        head = _recv_exact(sock, _HEAD.size, msg)
        req = json.loads(_recv_exact(sock, _HEAD.unpack(head)[0]))
        pid = os.fork()
        if pid == 0:
            sock.close()
            _child(fds, req)
        for f in fds:
            os.close(f)
        _, status = os.waitpid(pid, 0)
        sock.sendall(_HEAD.pack(os.waitstatus_to_exitcode(status) & 0xFFFFFFFF))


if __name__ == "__main__":
    serve(int(sys.argv[1]))
