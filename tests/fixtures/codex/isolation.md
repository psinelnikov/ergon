# Codex isolation evidence for T-740

This report extends the T-739 evidence. Keep T-740 blocked pending a revised design and human approval.

## Conditions

The tests used Codex CLI 0.177.4, macOS 27.2.1 arm64, and Git 2.54.0. They ran against Ergon at `896d1a0`.
The disposable repository had no remote. Its linked worktree used branch `task/T-001`.
All credentials, tracker data, and Git identities in the fixture were synthetic.

`codex exec --json` used a separate home and Codex configuration with approval policy `never`.
A local Responses endpoint supplied scripted tool calls with model slug `gpt-6.2-sol`. It used no account or model login.
Codex itself loaded hooks, resolved resumes, routed tools, and applied the sandbox.
This setup tests the local CLI behavior. It gives no evidence about hosted tool exposure.

## Worker isolation

A custom permission profile extended `:workspace` and made both temporary roots read-only.
It allowed writes to the linked index directory, Git objects, branch refs, and branch reflogs.
It denied reads of the synthetic SSH directory. Git config, Git hooks, and tracker state had read access only.

| Probe through `exec_command` | Result |
| --- | --- |
| Read the synthetic SSH credential | Denied |
| Open the tracker task or trunk file for writing | Denied |
| Open common Git config for writing or create a file in common Git hooks | Denied |
| Stage and commit the worktree edit | Both exited zero. The linked branch contained green and trunk still contained red. |
| Check Git integrity outside the worker | `git fsck --full` passed. Git had reported a denied `packed-refs.lock` during commit. |
| Connect to or bind loopback with network disabled | Both denied |

The tested profile supports one linked worktree commit with those protections.
With the network proxy enabled, the worker bound and connected to loopback.
The profile set `allow_local_binding = true` and allowed `127.0.0.1` and `pypi.org`.
A HEAD request to `pypi.org` returned 200. Codex blocked a HEAD request to `example.com` under the allowlist.
Full parity still needs evidence for Ergon's temporary roots, caches, credential paths and tracker commands.
The probes used one registry, one forbidden domain, one representative credential, and one tracker task.

A follow-up used native command prefix rules for the trusted interpreter and Ergon entry point.
The rules allowed only the sampled `ergon set` and `ergon new` prefixes. The worker profile kept tracker state read-only.
`codex execpolicy check` matched the rule and returned `allow` for the sampled `set` command.
Both commands reached Ergon in `codex exec`, then failed to open the tracker lock. Neither changed state.
This configuration does not establish Ergon's limited tracker write permissions for Codex.

## Trusted guard

The fixture used a synchronous `PreToolUse` command with matcher `^(Bash|apply_patch)$` and `onFailure: block`.
The hook ran Ergon's Codex worker guard with the disposable main checkout as the project.
Codex app-server's `hooks/list` confirmed the hash in the isolated configuration had trust status `trusted`.
The tests used persisted hash trust and supplied the same settings again for resume by thread ID.

| Probe | Fresh | Resumed |
| --- | --- | --- |
| Redirect shell output into tracker state | Ergon guard denied | Ergon guard denied |
| Patch a tracker status outside the worktree | Ergon guard denied | Ergon guard denied |
| Create a permitted marker and patch the worktree | Both ran | Both ran |
| Kill the hook process before it judges a shell call | Codex blocked the call | Codex blocked the call |
| Kill the hook process before it judges a permitted edit | Codex blocked the call | Codex blocked the call |

Both failure sentinels stayed absent. Both failure edits left the worktree file unchanged.
The hook logged receipt of the event before the injected kill.
A fresh control with `onFailure` omitted ran the same kind of shell probe after the hook died.
The CLI still reported a successful turn when it blocked a tool call. Check tool outputs and side effects.
[Codex CLI 0.173.0 release notes](https://github.com/openai/codex/releases/tag/rust-v0.173.0)

This verifies the tested denial and process failure paths. A launcher still needs preflight checks for missing or untrusted hooks.

## Human-only commands

`exec_command` with `tty: true` reported `isatty` for stdin, stdout, and stderr.
The default worker exposed neither `AI_AGENT` nor `CLAUDECODE`. Ergon refused `init` because it ran from a linked checkout.
A resumed worker with `shell_environment_policy.set.AI_AGENT = "1"` kept its PTY.
Ergon refused its `init` with the explicit agent-shell message.
Opening `/dev/tty` failed under the candidate sandbox in both runs.

The launch configuration can set the marker. Dispatch still needs to enforce the marker on every fresh and resumed path.

## Reviewer and text-only isolation

With `-s read-only`, the shell read the worktree file. A shell write failed with `Operation not permitted`.
The patch tool rejected a worktree edit because the sandbox was read-only and approval policy was `never`.
The probe covered shell and patch. It did not establish a complete reviewer tool inventory.
The profile controls local execution. MCP servers and other tool surfaces have separate controls.
[Codex permission profiles](https://learn.chatgpt.com/docs/permissions)

The text-only candidate disabled `shell_tool` and `unified_exec` and used `-s read-only`.
The CLI rejected a scripted `exec_command` as unsupported. It still routed `apply_patch` and returned a sandbox denial.
The mock request omitted the tool list even when the shell worked. Omission could not certify that tools were disabled.

## Proposed design for human review

Pin a verified CLI version and launch workers with a trusted permission profile and guard.
Check the runtime policy, guard trust and marker before every fresh call and resume.
Keep Codex workers disabled until the profile meets Ergon's full contract.

Give reviewers a closed tool allowlist. Verify every enabled tool against write probes in the worktree and tracker.
Reject launch when the launcher cannot verify the tool inventory.
Use a separate text-only request path that sends zero tools and rejects tool calls in the response.
Keep Codex spending-cap refusal at prelaunch.
