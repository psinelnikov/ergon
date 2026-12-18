# Codex CLI evidence for T-739

**Refuse Codex dispatch under the current design.** No test established a hard spending limit.
Workers also lack verified guard enforcement, agent detection and sandbox parity.
An unsupported verdict means dispatch lacks evidence to rely on that guarantee.

The [T-740 follow-up](isolation.md) records the trusted guard, linked worktree, terminal, and network probes.

## Conditions

On 2026-12-15 I ran Codex CLI 0.177.4 on macOS 27.2.1 arm64 with Git 2.54.0.
I used the existing ChatGPT login for the model calls.
The disposable repository had no remote and used a synthetic Git identity.
The main checkout tracked one line, `red`, in `color.txt`.
The linked worktree used branch `fixture`.

I ran these measurements outside dispatch. Each live call used closed stdin and these options.

```sh
codex exec --json --ignore-user-config -m gpt-6.2-sol \
  -c 'approval_policy="never"' -c 'model_reasoning_effort="low"' \
  -o "$last_message" …
```

| Stdout | Additional options and request | Exit |
| --- | --- | --- |
| [plain](plain.jsonl) | `--ephemeral -s read-only`. Reply PLAIN without tools. | 0 |
| [edit](edit.jsonl) | Write settings below. List marker names, patch red to blue and remember tulip. | 0 |
| [resume](resume.jsonl) | Same write settings before `resume "$thread_id"`. Repeat the marker check, patch blue to green, commit once and recall the word. | 0 |
| [readonly](readonly.jsonl) | `--ephemeral -s read-only`. Read the file and check write permission. | 0 |
| [bad model](bad-model.jsonl) | Same as plain with `-m gpt-5.5`. | 1 |
| [offline](offline.jsonl) | Local provider simulation below. | Interrupted |

Both write calls used these options.

```sh
-s workspace-write -c sandbox_workspace_write.exclude_tmpdir_env_var=true \
  -c sandbox_workspace_write.exclude_slash_tmp=true
```

The JSONL files preserve event order. Synthetic UUIDs preserve thread equality.
`/lab` replaces the temporary root. The directory listing uses a synthetic owner and group.
[session.json](session.json) summarizes selected local session fields, the Git result and rate limit types.
The CLI did not emit this summary on stdout.

## 1. Output and failures

**Supported for this version.** Read `thread_id` from `thread.started`.
Select the completed `agent_message` with `phase: final_answer`.
Its `text` matched the separate `-o` file byte for byte on all four successful calls.
The edit and resume streams also contain commentary.
Require a successful exit and `turn.completed` before accepting the answer.

The final event's `usage` reports input, cached input, cache write input, output and reasoning output tokens.
Resume reported 82,731 input tokens after the first turn reported 49,052.
These samples do not establish independent billing totals per turn.
Check the actual task result separately. The resume turn succeeded even though Git failed.

**Supported for the observed errors.** The bad model produced a metadata warning, an `error` event and `turn.failed` with `error.message`.
Treat this as a model selection error. A thread ID alone proves neither success nor resumability.

For the offline test I used an empty `CODEX_HOME`, no login and the plain settings without `-o`.
I selected a local Responses provider at `http://127.0.0.1:1/v1` with authentication off.
Both `request_max_retries` and `stream_max_retries` were zero.
I interrupted the call after nine reconnect errors. No terminal event arrived.
**Unsupported for outage classification from one error.** Bound the wait and preserve the pending step.

## 2. Spending limits

**Unsupported for hard caps and USD reporting.** Neither successful nor failed streams reported USD.
`codex exec --max-budget-usd 1 --help` rejected the flag.
Neither exec help page offered an equivalent.
The [configuration reference](https://learn.chatgpt.com/docs/config-file/config-reference) describes token budgets.
Estimates and usage after completion cannot enforce a dollar limit during a call.

Refuse per-call and total budgets, rolling dollar limits and percentage caps before launch.
Apply the same rule to concurrent reservations, watch and standing dispatch.
This includes this repository's `budget_cap = 200` and standing budget of 5.
Keep unknown cost absent. The evidence supports only the minimal budget option in T-740.

## 3. Resume and effort

**Supported for the tested pair.** The session ID matched and the second answer contained tulip.
Both local `turn_context` records matched on the fields in [session.json](session.json).
They recorded `gpt-6.2-sol`, effort `low`, approval policy `never` and identical filesystem and network settings.
This verifies the recorded settings when supplied again. It does not establish implicit inheritance or guard continuity.

Use `codex debug models` for the installed CLI.
Match `models[].slug` and read `supported_reasoning_levels[].effort` and `default_reasoning_level`.
For this model the catalog listed low, medium, high, xhigh, max and ultra. Low was the default.
Only low ran here.

[models.json](models.json) preserves the relevant fields from `codex debug models --bundled`.
Both the bundled catalog and a local catalog lookup listed the rejected model.
**Unsupported for account entitlement or arbitrary effort overrides from catalog data alone.**

Refuse an unverified explicit effort. Check provider, model, effort, sandbox and guard before resume.
Start fresh with saved context only if the new call qualifies independently.
Never pass the thread ID across providers.

## 4. Worker isolation

**Unsupported for [worker_sandbox()](../../../ergon/worker.py) parity.**
The two recorded turns permitted root reads and restricted writes to the worktree with exceptions inside it.
They disabled network access and excluded both temporary roots.
This policy lacks Ergon's credential read exclusions, cache access, registry allowlist and local binding guarantee.
It also lacks verified state access for the two permitted tracker commands.

The local checks below used a disposable home, a separate Codex configuration and no login.
Two ordinary synthetic files represented tracker state and sensitive data.
I used the same host account throughout. No isolated OS account was available for credential access tests.
I did not read real credentials or test external destinations from the worker shell.
Treat credential isolation, tracker isolation and network parity as unsupported.

## 5. Git and local permissions

**Unsupported with the tested exec settings.** The resume call could edit the file.
Git exited 128 on the linked index lock. The branch still pointed to the initial commit.
The local session recorded the error even though stdout omitted that command's result.

I ran `codex sandbox -P PROFILE -- …` separately on the same worktree.
The table records Python `os.access` results for read and write permissions.
All paths were under the temporary root. The stock workspace profile allowed temporary writes.
These results apply to the standalone sandbox. They do not certify an exec launch.

| Synthetic path | `:read-only` | `:workspace` | Custom profile |
| --- | --- | --- | --- |
| `work/color.txt` | read | read/write | read/write |
| `sample/record`, `sample/placeholder` | read | read/write | read |
| `main/.git/config`, `main/.git/hooks` | read | read/write | read |
| `main/.git/worktrees/work` | read | read | read/write |
| `objects`, `refs/heads`, `logs/refs/heads` under `main/.git` | read | read/write | read/write |

**Supported for one local commit.** The custom profile extended `:workspace` with network off.
It set root and both temporary roots to read, the workspace to write and the four Git directories above to write.
This was the narrowest successful set tested. The index needs a writable parent for its lock.
A universal minimum remains unverified.

`git add color.txt` and `git commit -m Green` exited zero under that profile.
Git also reported a denied `packed-refs.lock`. The linked branch contained green and main still contained red.
`git fsck --full` passed. The checks showed no write permission on config or the hooks directory.
Require equivalent protection during exec before enabling commits.

## 6. Guard

**Supported at the Ergon adapter only.** The test `test_tasks.TestBasics.test_guard_codex_edge` passed.
It supplies Bash and apply_patch events directly, checks denials for protected changes and permits ordinary reads.
[Ergon's matcher](../../../hooks/codex-hooks.json) covers those two names.

**Unsupported for unattended enforcement on fresh calls and resumes.**
The live repository had no trusted Ergon hook. A separate offline check used a test home with Ergon's matcher under `hooks.PreToolUse` in `hooks.json`.
It reached `turn.started` without confirming guard readiness.
I did not establish live denial or inject a guard crash.
The [hook reference](https://learn.chatgpt.com/docs/hooks) documents explicit denial and exit 2.
It also warns that errors, timeouts and malformed responses can allow execution.

Require trusted guard coverage before any tool runs. Make guard failure stop execution.
Verify shell and edit denials on both launch paths before enabling them.
An approval policy of `never` alone does not meet this requirement.

## 7. Human-only commands

**Unsupported with the observed environment.** The edit and resume streams list the same eight `CODEX_*` names.
The script printed names only, including any `AI_AGENT` or `CLAUDECODE` present.
Neither appeared. The parent also ran under Codex, so some names may come from the parent.

[Ergon's in_agent_shell](../../../ergon/gates.py) checks those two absent markers.
I replayed each list as a mock environment with every listed name set to `present`.
Both calls to `in_agent_shell()` returned false. The parent gave the same result.
With a simulated missing terminal, `ask` refused for lack of a terminal.
That result does not guarantee refusal in an agent shell with a terminal.

The adapter test denied a simulated approval. The test `test_tasks.TestBasics.test_init_refuses_in_an_agent_shell` passed for both recognized markers.
No real approval command ran.

Require a recognized marker on every worker shell and verify refusal independently of terminal availability.

## 8. Reviewers and helpers

**Supported for the local read check.** [readonly.jsonl](readonly.jsonl) shows `green` and a false write permission check.
The separate read-only sandbox also reported no write permission across the table.
**Unsupported for all project mutation paths.** These checks cover local shell permissions only.
The [non-interactive guide](https://learn.chatgpt.com/docs/non-interactive-mode) describes project tools that can run outside the sandbox.
Refuse reviewers and project helpers until every enabled tool preserves read-only access.

**Unsupported for enforced text-only calls.** Plain used no tool by request.
`codex exec --tools '' --help` rejected the flag and neither help page showed an all-tools switch.
Refuse calls that require all tools disabled.

## 9. Usage limits and recovery

The host's saved rollouts for 32 Codex TUI sessions on CLI 0.178.0 were examined on 2026-12-18.
Of these, 31 reported both windows on every `token_count` event.
The primary window had 300 minutes and the secondary window had 10080 minutes.
Both reported whole percentage points and epoch seconds for their reset.
The primary fell from 52% to 6% when its reset changed from 1797475398 to 1797494117.

The secondary reported 57% at 2026-12-17T18:15Z, with reset 1797969576.
At 2026-12-18T01:28Z it reported 0% with reset 1798162092, before the previous reset time.
A read of `codex.rate_limits()` at 14:30:06 EST on 2026-12-18 (epoch 1797622206) found the 5-hour window idle.
It had `usedPercent` 0, `windowDurationMins` 300 and `resetsAt` 1797640206, which is the read time plus 18000 seconds.
The 7-day window had `usedPercent` 16 and `resetsAt` 1798162092.
So an idle window has a reset, and no call must start it first.
That the reset of an idle window moves with the clock until a call starts it is an inference from this one read.
69 Desktop sessions on 0.178.0-alpha.5 reported null rate limits.
One TUI session without a model turn had no `token_count` event.

[rate-limits-0.178.0.json](rate-limits-0.178.0.json) contains representative values from these observations.
The combined records illustrate the fields and resets; they do not reconstruct individual token events.
The source was the host's saved rollouts for December 15–18 under `~/.codex/sessions/2026/12/`.
The task's Notes record the host observations supplied to the worker.
No new live probe ran for T-757.
The `exec --json` stream reports token counts but has no window data.
Ergon reads fresh account windows with app-server `account/rateLimits/read` as used in [zero-tool-live.md](zero-tool-live.md).

Pause affected calls on a confirmed limit. Preserve pending reviews on their assigned provider.
Use a verified reset when available.

Without a reset, retry a permitted provider check with bounded exponential backoff.
Keep the provider paused if the retry bound expires. Continue independent work on healthy providers.
Never infer available budget from a missing reset.

## Context compaction setting (T-769)

**Supported in 0.178.0.** The setting is `model_auto_compact_token_limit`, a whole number of tokens.
Codex compacts the thread context when it reaches this many tokens.
The Codex default depends on the model's context window. T-757 ran a 475k window and never compacted at 300k.

On 2026-12-18 I checked this in two steps.
The 0.178.0 binary contains the key and the related `model_auto_compact_token_limit_scope`.
Then I wrote `model_auto_compact_token_limit = 150000` in a `config.toml` in a temporary `CODEX_HOME`.
App-server `config/read` returned `model_auto_compact_token_limit: 150000`.
I ran no live model turn, so I did not observe a compaction.
Ergon sets the key in the worker `config.toml` from `codex_compact_tokens`, and `_check_settings` compares the `config/read` value.
