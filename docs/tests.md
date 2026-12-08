# Tests

```bash
python3 tests/run_parallel.py                  # every test, default_jobs() worker processes
python3 tests/run_parallel.py -j 4             # four workers
python3 tests/run_parallel.py test_ergon.TestAccept test_serve   # only these
```

The runner needs only the standard library. It finds the same tests as `unittest discover`, runs each one in a pool of worker processes, and prints a unittest-style report. It exits 1 if any test fails or errors. The default worker count is `default_jobs()` in `tests/run_parallel.py`: one per core, except on a Mac with both performance and efficiency cores, where it is performance cores plus efficiency cores ÷ 2. `-j` overrides it. Running the tests in parallel takes the suite from about 16 minutes to under 3 on a 12-core Mac. `-v` prints each test with its time.

The serial run still works, and gives the same results:

```bash
python3 -m unittest discover -s tests
```

Each test drives the real CLI against a throwaway git repo. Dispatch is tested with a fake `claude` on `PATH`, and `import` with a fake `gh`.
