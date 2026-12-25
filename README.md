# ergon

Ergon helps a team agree on what to build before an AI agent builds it, and it records why each change was made. It is a task tracker for repos where agents do much of the work. **Humans approve, agents execute.**

Without a plan, you prompt an agent until the feature works, then approve it with a quick "LGTM". The problem is fixed, but nobody knows why the change was made.

With ergon, the plan comes first:

- **Start from a goal.** You write a high-level goal as an epic, with why you want it. Once you approve it, an agent can break it into tasks.
- **Agree before the build.** People read, question and adjust each brief, so the request is clear before the first change. Then a human approves it.
- **Keep the reason.** Each task names its epic, if it has one, and each commit for a task cites the task ID. You can follow a change back to the goal behind it.

It can save tokens too: an agent that starts with a full brief should need fewer rounds of prompts.

## The core idea

- **One markdown file per task** and per epic (a goal that takes several tasks). Frontmatter is the state; the body is the brief. The files are local and gitignored by default, so a team that wants one queue and one record must [share them](docs/teams.md).
- **Every task has a tier**, a difficulty: `easy`, `medium`, `hard` or `human`. Ergon finds the cheapest model that can do it, on the CLIs of the `providers` line in `.ergon/config.toml`.
- **A task goes proposed → approved (`ready`) → worked (`doing`) → `done`.** In a repo with `.ergon/config.toml`, a request for work is filed as a task by default, and the agent waits for approval.
- **Agents never approve.** They can propose tasks, but only a human can approve one. The one exception is a narrow rule for [follow-ups approved by inheritance](docs/approvals.md). How strictly this holds depends on [signed approvals](docs/signed-approvals.md): without them it's a speed bump, not a security boundary.
- **Dispatch runs approved tasks** headless and in parallel: one git worktree, one `task/<ID>` branch and one headless worker per task. It never pushes code.

## Install

Ergon needs Python 3.9+ and git. Dispatch needs the CLI configured for each call: Claude Code (`claude`, the default) or Codex (`codex`). Mixed configurations may need both. The `import` command needs GitHub CLI (`gh`). See [installation and upgrade instructions](docs/install.md).

```bash
# 1. The plugin: hooks, agents, skills
claude plugin marketplace add ~/code/ergon        # or the git URL
claude plugin install ergon@ergon                 # user scope; hooks stay silent in repos without .ergon/config.toml

# 2. The CLI on your PATH (humans and agents both call `ergon`)
uv tool install -e ~/code/ergon                   # or: pipx install -e ~/code/ergon
```

## Quick start

**1. Set up the project**, from your own terminal (it refuses in an agent shell):

```bash
ergon init               # signed approvals: it prints the key steps, which are yours to do
ergon init --unsigned    # or, for a throwaway repo: no signing
```

With signing, nothing counts as approved until you've named your SSH key (`git config user.signingkey`), listed it in `.ergon/approvers`, and committed that file and `.ergon/config.toml` to the trunk. See [Signed approvals in local mode](docs/signed-approvals.md).

**2. File a task.** Ask your agent for the work, or file it yourself:

```bash
ergon new task "Fix the date parser" --tier sonnet
```

Fill in its `## What` and `## Done when`.

**3. Approve it**, after reading it:

```bash
ergon review             # everything waiting on you
ergon show T-001
ergon approve T-001      # humans only
```

**4. Work it or dispatch it.** Ask the agent to work `T-001`. To run it headless, use:

```bash
ergon dispatch --dry-run    # what would run
ergon dispatch              # run the approved tasks
ergon                       # the board
ergon serve                 # the same, read-only, in a browser
```

### Before you leave it running

- `ergon dispatch --watch` keeps picking up what you approve. The rolling cap defaults to 20% of each provider window and survives restarts. Set `budget_cap = "20%"` in `.ergon/config.toml` or use `--budget 20%`. Details: [Dispatch](docs/dispatch.md#spending-caps).
- Dispatch also prepares proposed tasks, which costs money: each dispatch scan that finds something stale runs `ergon prep`. The default is `prep = ["fill", "grade", "tag", "quiz", "restate", "mock", "arch", "diagram"]`; `prep = []` turns it off, and `ergon dispatch --dry-run` lists it as `would run  prep`. One step, `ergon mock [T-NNN ...]`, draws what a proposed task will look like before you approve it.

### When there's a choice to make

Features that agents propose follow one rule: "Build the smallest thing that meets the real requirements, and make its invariants explicit so it can be hardened or replaced later." If one approach meets it, the agent files that one (a worker's follow-up says `SINGLE: <why no second variant meets the rule>`). Only when two or more variants meet it do you get options, and you pick with `ergon choose` before approving. See [Choosing how a feature is built](docs/options.md).

## License

ergon is released under the [MIT License](LICENSE).

## Learn more

The guide to the workflow, schema and rules is [`skills/ergon/SKILL.md`](skills/ergon/SKILL.md), or `ergon guide`. `ergon -h` lists every command.

**Setting up**

- [Install and project setup](docs/install.md): what's in the box, what `ergon init` writes, creating epics
- [`.ergon/config.toml` reference](docs/configuration.md)
- [Agents other than Claude Code](docs/other-agents.md): Codex, Gemini, Cursor, Devin and the git hook
- [Signed approvals in local mode](docs/signed-approvals.md)

**Daily work**

- [Filing, approval and inheritance](docs/approvals.md); guide: [approval](skills/ergon/approval.md)
- [Choosing how a feature is built](docs/options.md); guide: [options](skills/ergon/options.md)
- [Epic or task?](skills/ergon/dispatch.md#epic-or-task)
- [Tasks, epics and commands](docs/commands.md): priority, prep, journals, mocks, the [concept map](skills/ergon/concepts.md)

**Running agents**

- [Dispatch](docs/dispatch.md): reviews, retries, standing dispatch, starting it at login (launchctl / systemctl), outages, diagnosing blocked tasks; guide: [dispatch](skills/ergon/dispatch.md)
- Worker effort examples for [Claude Code](docs/configuration.md#claude-code-worker-effort) and [Codex](docs/dispatch.md#codex-worker-effort).
- Gates and verification: [guide](skills/ergon/gates.md)
- [History](skills/ergon/history.md)
- [The REPRO rerun](REPRO.md): what it does, how well it has worked and how to measure it

**Sharing and integrations**

- [Shared task state for teams](docs/teams.md); guide: [shared mode](skills/ergon/shared.md); design: [shared-state.md](docs/shared-state.md)
- [Web board: `ergon serve`](docs/web-board.md); guide: [serve](skills/ergon/serve.md)
- [Importing issues](docs/importing.md), including [a tagged map from project history](docs/importing.md#build-a-tagged-map-from-project-history); guide: [import](skills/ergon/import.md)
- [Working with Obsidian](docs/obsidian.md)

**Contributing**

- [Tests](docs/tests.md)
