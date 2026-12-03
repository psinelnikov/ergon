# AGENTS.md

## Workflow

Every request for a change in this repo gets a task filed first (`ergon new task`), and the task must be approved (the `approved:` field) before the change is made. Do not implement first and file after.

## Repo notes

- Big files: `ergon/dispatch.py` (~6900 lines), `ergon/gates.py` (~4400), `tests/test_ergon.py` (~14800). Grep for a function or test name, then read ~150 lines around it — never read them whole.
- Test suite: `python3 tests/run_parallel.py` (~2 min, uses one process per core). Run single tests/classes by name, e.g. `python3 tests/run_parallel.py test_ergon.TestDispatchStatus`. Never run the serial `python3 -m unittest discover -s tests` — ~16 min.
- Dispatched-worker rules live in `.ergon/WORKER.md`.
