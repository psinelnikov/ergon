Ergon's own worker rules (the general ones on reads, diffs, edits and commits are in your agent file).

- The big files are ergon/dispatch.py (~6900 lines), ergon/gates.py (~4400) and tests/test_ergon.py (~14800). Never read them whole: `grep -n` the function or test name, then read about 150 lines around it.
- While you work, run only the test classes you touched, or single tests in a big class:
  `python3 tests/run_parallel.py test_ergon.TestDispatchStatus` (about 15s)
  `python3 tests/run_parallel.py test_ergon.TestDispatch.test_dispatch_lands_on_both_sides`
  Some classes are slow (test_ergon.TestDispatch, 51 tests, takes about 2 minutes): name the tests you need, not the class. `-v` prints each test's time.
- Run the full suite once, before RESULT: `python3 tests/run_parallel.py 2>&1 | tail -20`. On a failure, rerun just the failing tests by name.
