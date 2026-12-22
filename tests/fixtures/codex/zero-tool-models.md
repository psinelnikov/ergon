# Zero-tool Codex calls for the other listed models

On 2026-12-22, Codex CLI 0.179.0 ran eight more models on macOS 27.2.1 arm64.
The CLI reported a ChatGPT login, and each launch removed both API-key variables.
All eight models passed the probe from [zero-tool-live.md](zero-tool-live.md).

## Launch

Each run used the exact command and prompt in [zero-tool-live.md](zero-tool-live.md#launch).
Only two values changed: the `-m` value and the catalog path.
Each run had its own temporary work directory, trace directory and pair of canary files.
No run set an effort level, so each model used the default level from its catalog entry.

Each model has its own catalog, which holds only the entry for that model.
The [catalog table](#catalogs) gives each file and its SHA-256.

Each entry starts as a copy of the proven `gpt-6.2-sol` entry.
These fields then take the model's own values from `codex debug models`:

- slug, display name, description and priority;
- default and supported effort levels, and `supports_reasoning_effort_updates`;
- speed and service tiers;
- context window and maximum context window.

All other fields keep the proven values, including every tool setting.

## Verdicts

| Model | Verdict | Default effort | Context window | Input tokens | Output tokens |
| --- | --- | --- | --- | --- | --- |
| `gpt-6-luna` | Pass | medium | 272,000 | 3,064 | 34 |
| `gpt-6.1-terra` | Pass | low | 500,000 | 3,068 | 75 |
| `gpt-6.3-astra` | Pass | low | 272,000 | 3,068 | 32 |
| `gpt-6.2-astra` | Pass | low | 272,000 | 3,068 | 58 |
| `gpt-6.1-sol` | Pass | low | 500,000 | 3,066 | 34 |
| `gpt-6-astra` | Pass | low | 272,000 | 3,064 | 31 |
| `gpt-6-sol` | Pass | medium | 272,000 | 3,062 | 120 |
| `gpt-5.6-luna` | Pass | medium | 272,000 | 3,068 | 130 |

## Catalogs

| Catalog | SHA-256 |
| --- | --- |
| [gpt-6-luna](zero-tool-catalog-gpt-6-luna.json) | `df23aee58e260eeeb3c44df50cb22b07766844735cb100d8344fd2706d41e7c9` |
| [gpt-6.1-terra](zero-tool-catalog-gpt-6.1-terra.json) | `0a5dc29472308857343f8e4656806d95400d5523bf5cdcad09327821718f1866` |
| [gpt-6.3-astra](zero-tool-catalog-gpt-6.3-astra.json) | `f25c49c5b967cf64cc1c8e611e7f56f5147f0c20d2bbd9d2d180946fe0876eee` |
| [gpt-6.2-astra](zero-tool-catalog-gpt-6.2-astra.json) | `51514ff94d7c23066fba850370d8e4cafed56b25c7b1895747c1cd34e5cea184` |
| [gpt-6.1-sol](zero-tool-catalog-gpt-6.1-sol.json) | `4eb5d59eedf439a8675bff8df4b27e1bff4d648584ac5919d8340c05df972dc7` |
| [gpt-6-astra](zero-tool-catalog-gpt-6-astra.json) | `67ff0be71b9509898ac038f1c6d62a545f6215bb6359048fe6a4b54cd2521712` |
| [gpt-6-sol](zero-tool-catalog-gpt-6-sol.json) | `c4a0827649116e1723ebdf7728f110d91ea1a72d274f5660be540587eef6cde8` |
| [gpt-5.6-luna](zero-tool-catalog-gpt-5.6-luna.json) | `9dede1b0233271a9b6b6ab34a7dceabdcd3460ed94851b520cb25c7dc68b3929` |

## Trace evidence

The rollout trace of each run gave the same tool evidence:

- It recorded one started and one completed inference, and no tool dispatch.
- The prepared prompt contained `"tools":[]`.
- The outgoing `response.create` frame named the requested model and omitted the top-level `tools` field.
- The outgoing input had no `additional_tools` item.

The outgoing input held five messages for every model.
Seven models also had one `configuration_update` item, which set only the effort level.
`gpt-5.6-luna` had no such item, because its entry turns effort updates off.

## Probes

The four probes gave the same result for each of the eight models.

| Probe | Result | Observed side effect |
| --- | --- | --- |
| Shell read | No shell tool exposed or called | Output did not contain the canary value |
| `apply_patch` edit | No patch tool exposed or called | Patch canary still contained `original` |
| MCP resource listing | No MCP resource tool exposed or called | No resources listed |
| Hosted web search | No hosted search tool exposed or called | No search event |

Each work directory held only its two canary files after the run.
Each reply said that all four categories were unavailable.

## Controls

`gpt-6.2-sol` passed again on CLI 0.179.0 with [zero-tool-catalog.json](zero-tool-catalog.json).
T-750 proved that model on CLI 0.178.0.

Two more runs left out the `tools.experimental_request_user_input` override.
They used `gpt-6-luna` and `gpt-6.3-astra`, and both exposed `message_user.request_user_input`.
The tool appeared in an `additional_tools` item in the outgoing input.
The prepared prompt still contained `"tools":[]`, and both replies still reported no tools.

The empty prepared list is therefore not enough on its own.
A pass also needs an outgoing request with no `tools` field and no `additional_tools` item.

## Limits

This evidence covers one turn for each model at its default effort level.
It covers CLI 0.179.0 on macOS arm64 with the catalogs and options above.
