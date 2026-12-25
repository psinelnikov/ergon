# Install and set up a project

Ergon needs Python 3.9+ and git. The `import` command needs GitHub CLI (`gh`).

Install the CLI selected for each dispatch worker, reviewer and helper. Claude Code (`claude`)
is the default. Install Codex CLI (`codex`) for tiers that select Codex.
A mixed configuration can require both executables on the dispatch process's PATH.
Check the [Codex launch requirements](dispatch.md#codex-workers-and-reviews) before choosing a CLI version.
See the [Claude Code effort requirements](configuration.md#claude-code-worker-effort) for explicit worker effort.

## What's in the box

| Path | What |
|---|---|
| `ergon/` | the CLI package (`ergon -h`; `cli.py` is the entry point), plus the hook entry points |
| `hooks/hooks.json` | PreToolUse guard and Stop-time `check`. Both do nothing in a repo without ergon |
| `agents/task-{easy,medium,hard}.md` | worker agents: one task, commit citing its ID, end with `RESULT: done/blocked/asking` |
| `agents/task-diagnose.md` | read-only agent behind `ergon diagnose T-NNN`: says why a blocked task blocked, then `NEXT: fix`, `retry`, `replan` or `close` |
| `agents/task-verify.md` | read-only agent that checks a human task after its Commands block ran; `ergon approve` runs it and closes the task only on `VERIFY: pass` |
| `skills/ergon/` | the workflow guide, as a skill |
| `skills/task-audit/` | finds stale tasks and hands the human the close/drop commands |

## Install

```bash
# 1. The Claude Code plugin: hooks, agents, skills
claude plugin marketplace add ~/code/ergon        # or the git URL
claude plugin install ergon@ergon                 # user scope; hooks stay silent in repos without .ergon/config.toml

# 2. The CLI on your PATH (humans and agents both call `ergon`)
uv tool install -e ~/code/ergon                   # or: pipx install -e ~/code/ergon
```

Install the plugin when you use Claude Code interactively. For other interactive setups,
see [interactive guards](other-agents.md#interactive-guards).

## Upgrade

Update your ergon source checkout. Repeat the editable install with `uv tool install --force -e ~/code/ergon`
or `pipx install --force -e ~/code/ergon` if you need to refresh the CLI installation.
In Claude Code, refresh the marketplace and update the ergon plugin if you installed it.
Restart any standing dispatch processes after the upgrade.

### Release note for difficulty names and worker effort

The new difficulty names are `easy`, `medium` and `hard`. The old spellings
`haiku`, `sonnet` and `opus` still work as tier aliases. Worker effort is optional.
Upgrade ergon in every clone of a shared project before anyone writes the new difficulty names
or an `effort` setting.

## Move a project into `.ergon/`

Older projects keep ergon's files in `.ergon.toml`, `tasks/` and `.claude/worktrees/`. Ergon now keeps them all in `.ergon/`, and it reads no other layout.
In a project that still has the old one, every command and the guard refuse until a human moves the project.
They also refuse until the move is committed to the trunk.

A script in the ergon checkout moves one project, once. It needs Python 3.11 or newer.
It refuses to run in an agent shell, while dispatch runs, or while a task is doing, in review or parked.
It also refuses a project with `[shared]`.

Stop dispatch and `ergon serve` in the project first. Then do these steps in order:

1. Update the ergon plugin. An old plugin does not find the new config, so its guard would be off after the move.
2. Run the script. Without `--write` it prints the plan and changes nothing. Read the notes in the plan.

   ```bash
   python3 ~/code/ergon/scripts/move_to_dot_ergon.py ~/code/my-project
   python3 ~/code/ergon/scripts/move_to_dot_ergon.py ~/code/my-project --write
   ```

3. Commit on the trunk with the command that the script prints. Do not cite a task ID in the message.
4. Start dispatch again. If a login service starts it, first run `ergon dispatch --unit <launchd|systemd> --write`.
   Then load the unit again, because the unit names a log file in the state folder.

The script deletes no file. If a step fails, it undoes the steps before it.

## Set up a project

Run these commands in your project:

```bash
ergon init            # writes .ergon/config.toml with [signing], the task folders in .ergon/tasks, the .gitignore
                      # lines and the git commit-msg hook (other-agents.md), then prints your key steps
ergon init --unsigned # instead: no [signing] (hand-written approved: stamps count) and no hook
ergon init --hooks    # optional, any time: also the git commit-msg hook (other-agents.md)
ergon new epic "Ship the thing" --why "Users can't ship without it" --when-done "A release goes out with one command"
```

New projects use `.ergon/worktrees` for task and epic worktrees. Init adds it to `.gitignore`.
Put project agent overrides in `.ergon/agents`. Ergon ignores the files in `.claude/agents`.

**What a new project gets.** Run `ergon init` yourself, from your own terminal: it refuses in an agent shell (`CLAUDECODE` or `AI_AGENT` set) and writes nothing there, since an agent choosing whether approvals are signed is the thing signing is for. A new `.ergon/config.toml` gets `[signing]` ([Signed approvals in local mode](signed-approvals.md)), so a hand-written `approved:` stamp counts for nothing in any agent harness, and the commit-msg hook (if a `commit-msg` hook that isn't ergon's or `core.hooksPath` is in the way, init says so and carries on). Init makes no key, writes no approvers file and commits nothing: it prints the steps, which are yours, committing `.ergon/config.toml` among them (until `[signing]` is on the trunk, an edit of the working copy can turn it off). Until you've named your SSH key (`git config user.signingkey`), listed it in `.ergon/approvers` and committed that file to the trunk, `ergon approve` refuses and nothing counts as approved. A throwaway repo where that's too much can take `ergon init --unsigned`, which writes the config without `[signing]` and installs no hook unless `--hooks` is given. An existing `.ergon/config.toml` is never rewritten, `[signing]` or not; for one without it, init says approvals there are unsigned (to sign them, see "Turning it on" under [Signed approvals in local mode](signed-approvals.md)).

`--why` and `--when-done` are optional. Each one's text goes word for word under `## Why` and `## When it's done` in the epic's brief. `ergon new task` refuses both flags.

In your own terminal, `ergon new epic "Title"` asks for each one you leave out. A question comes with up to 4 numbered suggestions, in an order that means nothing. Type a number, several to combine them (`1 3`, `2 and 4`; their texts go in together, and `2 3 - also X` adds your own words), or answer in your own words. A vague answer gets a follow-up question with suggestions built from what you said, until the why names a problem someone has today and "when it's done" names something a person could check. What you typed or picked is written word for word. Press Enter to leave a section empty, and breakdown asks for it later: while the Why or When it's done is empty, a breakdown files no tasks. Its agent asks you instead, each question with up to 4 suggestions drawn from the brief and the code (none ranked; your own words are fine). `ergon breakdown E-NNN` prints them, `ergon serve`'s epic page lists them, and the `breakdown` history row keeps them (`asked`, `questions`). `ergon board` marks such an epic `<- breakdown waiting on Why / When it's done`. Write your answers into the brief and approve it again (filling a section changes what the approval covers): `ergon dispatch` then breaks the epic down again by itself, once per answered brief (each `breakdown` row records the brief `digest` it read, so the same brief is never re-run in a loop), or run `ergon breakdown E-NNN` now. With both filled, the breakdown plans tasks that together make every "When it's done" item true. Each step gives the configured helper the title and your answers. The helper has no tools and a 20-second timeout. If the call fails, ergon uses fixed suggestions and its own check for the rest of the command. With both flags given, in an agent shell (`CLAUDECODE` or `AI_AGENT` set), or when stdin isn't a terminal, nothing is asked or read and a section with no flag stays empty.

An agent in chat asks you the same two questions before it runs `ergon new epic`: why you want it, and what you expect once it's done. Each comes with at most 4 suggestions, unordered and none marked, of which you can pick several, plus room for your own words, and a vague answer gets a follow-up until the why names a problem someone has today and "when it's done" names something you could check. The agent passes your answers with `--why` and `--when-done` as you gave them; its own reading of the work goes in Goal. A dispatched agent has no one to ask, so it files the epic with both sections empty and says so in its final report. The skill (`skills/ergon/SKILL.md`, "Before `ergon new epic`") has the rules and a worked exchange.
