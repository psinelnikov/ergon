# AGENTS.md

## Workflow

Every request for a change in this repo gets a task first, filed with `ergon new task`. The task must be approved before the change is made, as its `approved:` field shows. Do not implement first and file after.

## Repo notes

- Big files: `ergon/dispatch.py` (~2300 lines), `ergon/gates.py` (~5400), `tests/test_dispatch.py` (~4400). Grep for a function or test name, then read ~150 lines around it — never read them whole.
- Tests are split by module: `tests/test_dispatch.py`, `tests/test_gates.py`, `tests/test_epic.py`, etc. `tests/test_ergon.py` (~1200 lines) holds only the shared fixtures (`Project`, `DispatchProject`, `PrepProject`) and no test classes.
- Test suite: `python3 tests/run_parallel.py` (~2 min, uses one process per core). Run single tests/classes by name, e.g. `python3 tests/run_parallel.py test_dispatch.TestDispatchStatus`. Never run the serial `python3 -m unittest discover -s tests` — ~16 min.
- Dispatched-worker rules live in `.ergon/WORKER.md`.

## Writing style

Write text that is easy to read. Keep a natural tone. These rules come from ASD-STE100 (Simplified Technical English).

They cover all text in the repo and its state:

- docs, README, skill files and agent prompts;
- task and epic files: briefs, Done when and Notes;
- CLI messages, help text, docstrings and code comments;
- commit messages.

Follow these rules:

- An instruction sentence has at most 20 words.
- A describing sentence has at most 25 words.
- A paragraph has one topic and at most six sentences.
- A sentence gives one instruction, in the imperative.
- One word has one meaning. Use ergon's own terms, such as "brief", "stamp", "trunk" and "worktree". Do not use synonyms for them.
- Do not put parentheses or dashes inside other parentheses or dashes. Make the aside a separate sentence.
- Use the active voice by default.

Two parts of STE do not apply here:

- The controlled dictionary. It has no word for `worktree`, `dispatch` or `rebase`, and its approved verbs make text stiff.
- The ban on most "-ing" forms, and the other fine grammar rules.

`ergon check --style` lists long sentences, long paragraphs and nested parentheses. It uses the 25-word limit for every sentence, because it cannot find the instructions. It does not read commit messages, and it does not look at dashes. The rules still cover both.
