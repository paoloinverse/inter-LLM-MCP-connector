# Provider Setup Guides

One guide per provider family: base URL, key handling, model selection, thinking
controls, multimodal limits and the parameter adjustments the sanitization
engine will report as warnings.

| Guide | Provider value | Native API | Thinking control | Multimodal input |
| :-- | :-- | :-- | :-- | :-- |
| [OpenAI](openai.md) | `openai` | Chat Completions / Responses | `reasoning_effort`, reasoning summaries | images, audio (wav/mp3) |
| [OpenAI-compatible](openai.md#openai-compatible-endpoints) | `openai_compat` | Chat Completions | as the endpoint supports | as the endpoint supports |
| [DeepSeek](deepseek.md) | `deepseek` | Chat Completions | `reasoning_content` extraction | text only |
| [Anthropic](anthropic.md) | `anthropic` | Messages | `thinking_budget`, `reasoning_effort` | images, PDFs |
| [Google Gemini](gemini.md) | `gemini` | `generate_content` | `thinking_budget`, `thinking_level` | images, audio, video, PDFs |

Every guide assumes the same three commands. A profile's id is derived from its
name unless `--id` is given; the first profile in an empty store becomes active.

```bash
subagent-mcp config profiles create "My profile" --provider <value> --model <model>
subagent-mcp config key set my-profile        # prompts; the value is never echoed
subagent-mcp config profiles list             # the active profile is marked *
```

API keys live in the OS keyring (Windows Credential Manager, macOS Keychain,
Linux Secret Service). The profile JSON only stores a `keyring_ref`. For
headless machines see [Troubleshooting](../troubleshooting.md#keyring-headless-linux).

## Common request fields

All providers accept the same `query_subagent` arguments (spec 3.1):

| Field | Meaning |
| :-- | :-- |
| `prompt` | The task text (required). |
| `system_prompt` | Overrides the profile default for this call. |
| `profile` | Target profile id; defaults to the active profile. |
| `attachments` | `path` / `base64` / `url` sources; MIME type auto-detected when omitted. |
| `include_thinking` | Return the reasoning trace; profile policy can forbid the override. |
| `parameters` | Per-call `temperature`, `top_p`, `top_k`, `max_tokens`, penalties, `stop`, `reasoning_effort`, `thinking_budget`, `seed`, `response_format`. |

Unsupported or conflicting parameters are stripped by the sanitization engine
and reported in `metadata.warnings` (visible in the GUI inspector's Warnings
tab), never silently forwarded.

## Choosing a profile in a client

```json
{"prompt": "Summarize this PDF", "profile": "anthropic-prod", "attachments": []}
```

The model can discover profiles with the `list_profiles` tool, which returns
each profile's provider, model and capability flags. `list_models` queries the
selected provider's live model listing.
