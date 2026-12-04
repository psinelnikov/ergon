# AGENTS.md

## Workflow

Every request for a change in this repo gets a task filed first (`ergon new task`), and the task must be approved (the `approved:` field) before the change is made. Do not implement first and file after.

## Repo notes

- Big files: `ergon/dispatch.py` (~2100 lines), `ergon/gates.py` (~5300), `tests/test_dispatch.py` (~4100). Grep for a function or test name, then read ~150 lines around it — never read them whole.
- Tests are split by module: `tests/test_dispatch.py`, `tests/test_gates.py`, `tests/test_epic.py`, etc. `tests/test_ergon.py` (~1200 lines) holds only the shared fixtures (`Project`, `DispatchProject`, `PrepProject`) and no test classes.
- Test suite: `python3 tests/run_parallel.py` (~2 min, uses one process per core). Run single tests/classes by name, e.g. `python3 tests/run_parallel.py test_dispatch.TestDispatchStatus`. Never run the serial `python3 -m unittest discover -s tests` — ~16 min.
- Dispatched-worker rules live in `.ergon/WORKER.md`.
