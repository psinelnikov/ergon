Ergon's own worker rules (the general ones on reads, diffs, edits and commits are in your agent file).

- The big files are ergon/dispatch.py (~2300 lines), ergon/gates.py (~5400) and tests/test_dispatch.py (~4400). Tests are split by module (tests/test_dispatch.py, tests/test_gates.py, ...); tests/test_ergon.py (~1200) holds only the shared fixtures (`Project`, `DispatchProject`, `PrepProject`) and no test classes. Never read them whole: `grep -n` the function or test name, then read about 150 lines around it.
- While you work, run only the test classes you touched, or single tests in a big class.
  To run a class, use `python3 tests/run_parallel.py test_dispatch.TestDispatchStatus`, which takes about 15s.
  To run one test, use `python3 tests/run_parallel.py test_dispatch.TestDispatch.test_dispatch_lands_on_both_sides`.
  Some classes are slow (test_dispatch.TestDispatch, 70 tests, takes about 2 minutes): name the tests you need, not the class. `-v` prints each test's time.
- Run the full suite once, before RESULT: `python3 tests/run_parallel.py 2>&1 | tail -20`. On a failure, rerun just the failing tests by name.
- Run the full suite in the foreground, in one command. Never start it in the background and check on it.
- Keep each command's output under about 150 lines. Pipe long output through `head` or `tail`, or narrow the `rg` pattern.
- Read only the lines you need. Do not print the same range of a file twice.
- Reason: each turn sends the whole conversation again, so output adds cost to every later turn.
- Your Bash runs in a sandbox. Some tests skip there: the pty tests, the tests that open `/dev/tty` and the REPRO-sandbox tests. Those skips are expected, not failures to fix; the dispatcher's gates run them outside the sandbox. Don't chase them or change code to make them run in your shell.
- If `python3` dies with exit 137, neither the sandbox nor the tests did it. Exit 137 means the process was killed, often before it prints anything. RansomWhere, the anti-ransomware tool on this Mac, kills Homebrew Python when it writes files and its rule for it was reset. A `brew upgrade python@3.14`, for example, resets the rule. Don't switch to another Python, and don't touch RansomWhere or its rules. Stop blocked and say a human must set Homebrew Python 3.14's rule back to allow.
- Its default worker count is `default_jobs()` in tests/run_parallel.py: one per core, or performance cores plus efficiency cores ÷ 2 on a Mac that has both. `-j` overrides.
- Never run the serial `python3 -m unittest discover -s tests` for the whole suite: about 16 minutes, past the 600 s command limit, killed.
- Don't end a turn while a background command is still running. In a headless run nothing resumes the session, so it sits idle until the dispatch timeout. Wait for it in the foreground, or pick a test selection that finishes in time.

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
