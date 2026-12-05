Ergon's own worker rules (the general ones on reads, diffs, edits and commits are in your agent file).

- The big files are ergon/dispatch.py (~2300 lines), ergon/gates.py (~5400) and tests/test_dispatch.py (~4400). Tests are split by module (tests/test_dispatch.py, tests/test_gates.py, ...); tests/test_ergon.py (~1200) holds only the shared fixtures (`Project`, `DispatchProject`, `PrepProject`) and no test classes. Never read them whole: `grep -n` the function or test name, then read about 150 lines around it.
- While you work, run only the test classes you touched, or single tests in a big class:
  `python3 tests/run_parallel.py test_dispatch.TestDispatchStatus` (about 15s)
  `python3 tests/run_parallel.py test_dispatch.TestDispatch.test_dispatch_lands_on_both_sides`
  Some classes are slow (test_dispatch.TestDispatch, 70 tests, takes about 2 minutes): name the tests you need, not the class. `-v` prints each test's time.
- Run the full suite once, before RESULT: `python3 tests/run_parallel.py 2>&1 | tail -20`. On a failure, rerun just the failing tests by name.
- Your Bash runs in a sandbox. Some tests skip there: the pty tests and the REPRO-sandbox tests. Those skips are expected, not failures to fix; the dispatcher's gates run them outside the sandbox. Don't chase them or change code to make them run in your shell.
- If `python3` dies with exit 137 (killed, often before it prints anything), neither the sandbox nor the tests did it: RansomWhere, the anti-ransomware tool on this Mac, has its rule for Homebrew Python reset (for example by `brew upgrade python@3.14`) and kills it when it writes files. Don't switch to another Python and don't touch RansomWhere or its rules: stop blocked and say a human must set Homebrew Python 3.14's rule back to allow.
- Its default worker count is `default_jobs()` in tests/run_parallel.py: one per core, or performance cores plus efficiency cores ÷ 2 on a Mac that has both. `-j` overrides.
- Never run the serial `python3 -m unittest discover -s tests` for the whole suite: about 16 minutes, past the 600 s command limit, killed.
- Don't end a turn while a background command is still running: in a headless run nothing resumes the session, so it sits idle until the dispatch timeout. Wait for it in the foreground, or pick a test selection that finishes in time.
