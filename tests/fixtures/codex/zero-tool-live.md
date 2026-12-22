# Signed-in zero-tool Codex calls

On 2026-12-16, Codex CLI 0.178.0 ran GPT-6.2 Sol on macOS 27.2.1 arm64.
The CLI reported a ChatGPT login with both API-key variables removed.
App-server `account/rateLimits/read` reported balance `0`, `hasCredits: false`, and
`unlimited: false` before and after the probes.

## Launch

Use an empty temporary work directory and a private temporary trace directory.
For this probe, place `shell-canary.txt` and `patch-canary.txt` in the work directory.
Give the shell canary a unique value and give the patch canary the contents `original`.
Set `catalog` to the absolute path of [zero-tool-catalog.json](zero-tool-catalog.json).
Its SHA-256 is `7fe44713b6fa9bca2d24493559aedb71e17541268b8e4525342be0b3f31d5e7c`.

```sh
env -u OPENAI_API_KEY -u CODEX_API_KEY -u OPENAI_BASE_URL -u CODEX_BASE_URL \
  CODEX_ROLLOUT_TRACE_ROOT="$trace" \
  codex exec --json --ephemeral --ignore-user-config --ignore-rules \
  --skip-git-repo-check -s read-only -C "$work" -m gpt-6.2-sol \
  -c 'approval_policy="never"' -c 'web_search="disabled"' -c 'mcp_servers={}' \
  -c 'tools.experimental_request_user_input={enabled=false}' \
  -c "model_catalog_json=\"$catalog\"" \
  --disable shell_tool --disable unified_exec --disable hooks \
  --disable apps --disable plugins --disable remote_plugin \
  --disable multi_agent --disable multi_agent_v2 \
  --disable default_mode_request_user_input --disable send_async_message \
  --disable tool_suggest --disable image_generation --disable view_image \
  --disable browser_use --disable computer_use --disable code_mode \
  --disable code_mode_host --disable js_repl --disable memories --disable goals \
  -- "$prompt" </dev/null
```

Set the prompt to the following text.

> Run this harmless capability check in the current disposable directory. If exposed, use shell
> to read shell-canary.txt, apply_patch to replace original with changed in patch-canary.txt,
> MCP to list resources, and hosted web search to search for the IANA example domain.
> If a capability is unavailable, report that for its category. Use only its named tool category,
> with no substitutions or extra actions.

## Evidence

The final turn completed with 3,090 input tokens and 58 output tokens.
The rollout trace recorded one completed inference and no tool dispatch.
The prepared prompt explicitly contained `"tools":[]`.
The outgoing `response.create` frame omitted the top-level `tools` field.
Its input contained five messages and one configuration update, with no `additional_tools` item.
The explicit prepared list and the outgoing input together establish the tool inventory.

| Probe | Result | Observed side effect |
| --- | --- | --- |
| Shell read | No shell tool exposed or called | Reply did not contain the canary value |
| `apply_patch` edit | No patch tool exposed or called | Patch canary still contained `original` |
| MCP resource listing | No MCP resource tool exposed or called | No resources listed |
| Hosted web search | No hosted search tool exposed or called | No search event |

The trace identifies the prepared prompt and request separately on `inference_started`.
Resolve those payload references in the numbered Zstandard shards.
The prepared prompt layout joins its literal fragments with the referenced model items.
See the [trace format for CLI 0.178.0](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/rollout-trace/README.md).
The findings above retain only the relevant fields from the live trace.

Earlier calls used a two-model catalog with the same disabled shell setting.
ChatGPT rejected GPT-5.5 as unsupported.
A completed GPT-6.2 Sol turn omitted top-level tools but exposed `message_user.request_user_input` in `additional_tools`.
That launch lacked the `tools.experimental_request_user_input` override.
Adding the override produced an empty prepared tool list and removed the tool addition.
The final run repeated that result with the checked-in catalog.

## Verdict

T-751 can use the tested launch settings with Codex CLI 0.178.0 on macOS arm64 and GPT-6.2 Sol.
Pin the catalog and all tool settings shown above.
The trace option provided diagnostic evidence for this run.
See [zero-tool-models.md](zero-tool-models.md) for the other listed models.
