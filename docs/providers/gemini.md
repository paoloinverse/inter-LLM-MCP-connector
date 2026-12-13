# Google Gemini

Provider value: `gemini`. The adapter uses `google-genai`'s async surface
(`client.aio`) and is the only provider in this build with native **video**
support and a Files API lifecycle.

| | |
| :-- | :-- |
| Default base URL | `https://generativelanguage.googleapis.com` |
| Typical models | `gemini-*` (use `list_models` for the account's current list) |
| Thinking | `ThinkingConfig(include_thoughts, thinking_budget, thinking_level)` |
| Multimodal | images, audio, video, PDFs (inline or Files API) |
| Structured output | supported (`json_object`; `json_schema` downgraded with a warning) |

## 1. Create the profile and store the key

```bash
subagent-mcp config profiles create "Gemini flash" --provider gemini \
  --model gemini-2.5-flash
printf '%s' "$GOOGLE_API_KEY" | subagent-mcp config key set gemini-flash --stdin
```

Keys come from Google AI Studio (`aistudio.google.com/apikey`). The adapter
also accepts `GEMINI_API_KEY` in the opt-in smoke tests; the profile/keyring
path is the same.

## 2. Thinking

| Parameter | Behaviour |
| :-- | :-- |
| `include_thinking` | Sets `include_thoughts=True`; thought parts become `ThinkingBlock`s and `usage.thinking_tokens` is filled from `thoughts_token_count`. |
| `thinking_budget` | Explicit token budget (`ThinkingConfig.thinking_budget`). |
| `reasoning_effort` | Maps `low` / `medium` / `high` to `ThinkingLevel.LOW` / `MEDIUM` / `HIGH`. |

Token accounting: `usage.input_tokens` comes from `prompt_token_count`,
`usage.output_tokens` from `candidates_token_count` and `usage.thinking_tokens`
from `thoughts_token_count`.

Without `include_thinking` the model still reasons internally; you just do not
receive the trace. Thinking controls are only sent when one of the three
fields is set, so profiles that never think keep the provider defaults.

## 3. Parameter rules

| Parameter | Behaviour |
| :-- | :-- |
| `max_tokens` | Mapped to `GenerateContentConfig.max_output_tokens`. |
| `temperature`, `top_p`, `top_k`, penalties, `seed`, `stop` | Supported. |
| `response_format` | `json_object` sets `response_mime_type=application/json`; `json_schema` is downgraded with a warning (kernel v1 carries no schema payload). |
| Timeout | The profile's `connection.timeout_sec` is multiplied by 1000 for `HttpOptions.timeout`, which the SDK takes in **milliseconds**; values below 10 s are raised to 10 s because the API rejects shorter deadlines. |

## 4. Multimodal and the Files API

* **Images, audio, video, PDFs** - all native. Attachments up to **4 MiB per
  file** are sent inline as base64; larger media is uploaded through the Gemini
  Files API, polled until `ACTIVE`, referenced by `file_data`, and **deleted in
a `finally` block** after inference (spec 5.2).
* **URLs** - the SP-03 resolver downloads them (SSRF-guarded) and then applies
  the inline/Files-API decision; Gemini's `url_inputs` capability is false.
* `path` attachments must be inside `file_io.allowed_read_dirs`; `base64`
  attachments are capped by `max_inline_base64_bytes` (default 4 MB) before
  routing.

Video and audio uploads can take a few seconds; the Files API poll uses the
adapter's clock and timeout, not the HTTP request timeout.

## 5. Troubleshooting

| Symptom | Likely cause |
| :-- | :-- |
| `400 API key not valid` | Wrong key, or the key is restricted to another API. |
| `429 RESOURCE_EXHAUSTED` | Quota/rate limit; lower `connection.max_concurrency`. |
| `404 model not found` | The model id is not available to this key; use `list_models`. |
| Upload stuck in `PROCESSING` | Provider-side processing; the lifecycle polls until `ACTIVE` or the timeout. |
| `thinking_budget` ignored | The selected model does not support thinking budgets; try `reasoning_effort` or a thinking-capable model. |
