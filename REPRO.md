# The REPRO rerun

The rerun checks a failed review. This file says what it does, how well it has worked and how to measure it. It does not recommend keeping or removing it.

## What it does

A reviewer ends a failed review with a `REVIEW: fail` line. Before that line, it writes `REPRO: <shell command>` and `EXPECT: <what the output shows when the task is right>`. If no run can prove the fail, it writes `REPRO: none — <rule>` instead.

`parse_repro` reads these lines. The last `REPRO` and `EXPECT` lines win. Then `check_repro` reruns the command:

1. It makes a scratch worktree at the branch tip. The worktree is `<worktrees>/<ID>-repro`, and dispatch always removes it.
2. It checks the command with the guard's Bash check.
3. It starts a sandbox, and runs a probe in it first.
4. It runs the command under the gate timeout of 15 minutes.
5. It checks that the task's worktrees and branch did not change.

The fail goes to a fix round only if the command exits non-zero and nothing above went wrong. The `review` row in the history records the result in its `repro` field: `cmd`, `exit`, `seconds`, `log`, `kept` and `sandbox`.

Both reviewers give a REPRO, the Claude one and the Codex one. Both run read-only, so each fail gets the same rerun.

## What each result means

| Result | Fix round? | Why |
| --- | --- | --- |
| Exit non-zero | Yes | The run proves the fail. |
| Exit 0 | No, a human | The command shows no defect. |
| Timeout | No, a human | A timeout proves nothing. |
| Command not found (exit 126 or 127) | No, a human | The command is broken, not red. |
| Refused by the guard | No, a human | The command never ran. |
| Refused by the sandbox | No, a human | A denied write, read or connection proves nothing. This also covers a missing sandbox tool. |
| No `REPRO` line | No, a human | No run proves the fail. |
| `REPRO: none` | Yes | There is no rerun. The fail stands as written. |

A blocked task keeps the reviewer's reason and the rerun's output in its Notes. A non-zero exit that shows a sandbox denial goes to the sandbox row. A run that changes the task's branch or worktree also goes to a human.

## Limits on the command

- **Scratch worktree.** It holds only committed files. Ignored folders such as `node_modules` are missing, so a test runner that needs them fails or fetches them.
- **Sandbox.** It is `sandbox-exec` on macOS and `bwrap` on Linux. The command can write only in the scratch worktree, its own temp directory and `/dev`. Without a working sandbox, the command never runs.
- **Network.** Only loopback works. A failed lookup or an unreachable network counts as a sandbox refusal.
- **Credentials.** Reads of `~/.ssh`, `~/.aws`, `~/.gnupg`, the keychain and similar paths are denied. On Linux, host unix sockets such as the ssh-agent are hidden too.
- **Environment.** Dispatch drops names that look like credentials, such as `KEY`, `TOKEN` or `SECRET`. It keeps `PATH`, `HOME`, `LANG` and the temp variables. The log lists the dropped names, not their values.
- **Timeout.** The gate timeout is 15 minutes.
- **Output.** Notes and later prompts get the tail of the output, fenced as data. The full output stays in the log under `<state>/runs/`.

## Why it exists

E-015 and T-383 added the rerun, so that a fail stands only when a run proves it. T-391 added the sandbox. T-463 denied the network and credential reads, and ran the guard's check first. T-471 hid filesystem unix sockets. T-641 added a PID namespace on Linux.

## Results so far

The figures come from one project, from 2026-12-07 to 2026-12-13. All reviews used a Claude reviewer.

| Measure | Value |
| --- | --- |
| Reviews | 49 on 35 tasks |
| Review verdicts | 34 pass, 14 fail, 1 offline |
| Review cost and time | $15.92, 51 minutes |
| Fails marked `REPRO: none` | 2 |
| Commands that dispatch reran | 12 |
| Fails that the rerun kept | 12 |
| Fails that the rerun rejected | 0 |
| Kept although no test ran | 3 |
| Total rerun time | 213 seconds, 211 of them in those 3 |

Of the 12 commands, 9 searched text in files or in the commit message. The other 3 needed the network to fetch a test runner. Their runs failed, so the rerun kept the fails, but no valid proof backed them. So 3 of the 12 kept fails had no valid proof. T-881 covers that bug.

The rerun rejected no fail in this sample. This repo has no recorded reviews, because `review` is not set.

## How to measure it

Run these commands over `<state>/runs/history.jsonl`. They only read the file. On a file with no review rows, each prints 0, `null` or nothing. The `kind` test leaves out the rows that a human-command verification writes.

Reviews, and reviews by verdict:

```sh
jq -s '[.[] | select(.event=="review" and .kind==null)] | length' history.jsonl
jq -s '[.[] | select(.event=="review" and .kind==null)] | group_by(.verdict) | map({(.[0].verdict): length}) | add' history.jsonl
```

Fails, reruns and kept fails:

```sh
jq -s '[.[] | select(.event=="review" and .verdict=="fail" and .kind==null)] | length' history.jsonl
jq -s '[.[] | select(.repro.cmd != null)] | length' history.jsonl
jq -s '[.[] | select(.repro.kept == true)] | length' history.jsonl
```

Fails marked `REPRO: none`:

```sh
jq -s '[.[] | select(.repro.none != null)] | length' history.jsonl
```

Slow reruns, longest first:

```sh
jq -r 'select(.repro.seconds > 30) | [.task, .repro.seconds, .repro.exit, .repro.cmd] | @tsv' history.jsonl | sort -k2 -nr
```

To judge a kept fail, open its log in `.repro.log`. Check that the command ran a test and did not stop on a missing tool or network.

## How to decide

Facts that would count for keeping it:

- It rejects fails that are wrong, so the rerun saves fix rounds.
- Its kept fails nearly always have a valid proof.
- Its reruns are quick.
- It catches reviewer claims that no run supports.

Facts that would count for removing it:

- It rejects almost no fails, so it costs code and time and changes few outcomes.
- Many kept fails have no valid proof, as with the 3 in the results above.
- Sandbox refusals often block a task that a human must then read.
- The sandbox and its limits cost more to maintain than the rerun saves.
