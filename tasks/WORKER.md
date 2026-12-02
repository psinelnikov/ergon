# Running this repo's tests (worker rules)

- Run the full suite with `python3 tests/run_parallel.py` (about 3 minutes on a 12-core Mac; it runs one process per core).
- Run a single class or test with `python3 tests/run_parallel.py test_ergon.TestX` (or `test_ergon.TestX.test_name`).
- Never run the serial `python3 -m unittest discover -s tests` for the whole suite: it takes about 16 minutes, goes past the 600 s command limit, and gets killed.
- Don't end a turn while a background command is still running. In a headless run nothing resumes the session, so it sits idle until the dispatch timeout. Wait for the command in the foreground, or use a single test selection that finishes in time.
