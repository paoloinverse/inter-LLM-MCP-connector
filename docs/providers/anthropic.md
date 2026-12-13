# Anthropic (Claude)

Provider value: `anthropic`. The adapter targets the Messages API through the
`anthropic` Python SDK (2.20 in this build).

| | |
| :-- | :-- |
| Default base URL | `https://api.anthropic.com` |
| Typical models | `claude-*` (use `list_models` for the account's current list) |
| Thinking | `thinking={"type": "enabled", "budget_tokens": N}` |
| Multimodal | images (base64 or URL), PDFs (base64 document blocks) |
| Structured output | not supported by this adapter (needs a JSON schema, kernel v1 has none) |

## 1. Create the profile and store the key

```bash
subagent-mcp config profiles create "Claude prod" --provider anthropic \
  --model claude-haiku-4-5
printf '%s' "$ANTHROPIC_API_KEY" | subagent-mcp config key set claude-prod --stdin
```

Keys come from console.anthropic.com.

## 2. Thinking and the max_tokens rule

Anthropic requires `budget_tokens >= 1024` **and** `budget_tokens < max_tokens`.
This build applies safe defaults and reports every adjustment:

| Situation | Behaviour |
| :-- | :-- |
| `include_thinking: true`, no `thinking_budget` | Budget defaults to **4096** with a warning. |
| `include_thinking: true`, no `max_tokens` | `max_tokens` defaults to **8192** (4096 + 4096) so the default budget fits, with a warning. |
| `thinking_budget` >= `max_tokens` | The budget is reduced to `max_tokens - 1024` (minimum 1024) with a warning. |
| `max_tokens` <= 1024 with thinking on | A clean `ProviderError` explains the conflict; the upstream call is not made. |
| Thinking off | `max_tokens` defaults to 4096 with a warning (the Messages API requires it). |

`reasoning_effort` maps to `output_config.effort` (`low` / `medium` / `high`).
Thinking blocks are returned as `ThinkingBlock`s only when `include_thinking`
is true; redacted thinking blocks are omitted with a warning.

## 3. Parameter rules

The Anthropic 2.x Messages API has no sampling parameters. The sanitization
engine therefore **always strips** `temperature`, `top_p`, `top_k`, `seed`,
`frequency_penalty` and `presence_penalty`, with one warning per parameter. The
plan's "set temperature=1 when thinking is enabled" rule is not applicable to
this SDK surface.

| Parameter | Behaviour |
| :-- | :-- |
| `max_tokens` | Required by the API; mapped 1:1 (see defaults above). |
| `thinking_budget` | `budget_tokens` when thinking is enabled. |
| `reasoning_effort` | `output_config.effort`. |
| `stop` | `stop_sequences`. |
| `temperature`, `top_p`, `top_k`, penalties, `seed` | Stripped with warnings. |
| `response_format` | Stripped with a warning (`json_schema` needs a schema payload). |

## 4. Attachments

* **Images** - base64 or URL, sent as image blocks.
* **PDFs** - base64 `document` blocks (native PDF support).
* **Audio / video** - not supported by this adapter.

`path` attachments must be inside `file_io.allowed_read_dirs`; `base64`
attachments are capped by `max_inline_base64_bytes` (default 4 MB). Large PDFs
must stay under the provider's request-size limit.

## 5. Troubleshooting

| Symptom | Likely cause |
| :-- | :-- |
| `temperature dropped for anthropic` | Expected: the Messages API has no sampling parameters. |
| `thinking_budget ... reduced` | `max_tokens` is not above the requested budget; raise `max_tokens`. |
| 400 `max_tokens: must be greater than thinking.budget_tokens` | An older build without the SP-08 guard; upgrade. |
| 401 / `authentication_error` | Wrong or revoked key. |
| 529 `overloaded_error` | Provider-side overload; retry later or lower concurrency. |
