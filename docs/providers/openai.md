# OpenAI (and OpenAI-compatible endpoints)

Provider values: `openai` (the public API) and `openai_compat` (any endpoint that
speaks the OpenAI Chat Completions protocol: vLLM, LM Studio, Ollama's OpenAI
endpoint, OpenRouter, a company gateway, ...).

| | `openai` | `openai_compat` |
| :-- | :-- | :-- |
| Default base URL | `https://api.openai.com/v1` | `https://api.example.com/v1` (you set it) |
| API key | platform.openai.com API key | whatever the endpoint expects |
| Thinking | Responses API reasoning summaries | Responses API for reasoning-named models; otherwise no trace |
| Multimodal | images, audio (wav/mp3) | whatever the endpoint accepts |

## 1. Create the profile

```bash
# Public OpenAI
subagent-mcp config profiles create "OpenAI fast" --provider openai --model gpt-4o-mini

# A local OpenAI-compatible server
subagent-mcp config profiles create "Local vLLM" --provider openai_compat \
  --base-url http://127.0.0.1:8000/v1 --model Qwen/Qwen3-8B
```

`config profiles create` fills the provider's default base URL when `--base-url`
is omitted and makes the first profile active. Add `--id my-id` to choose the id
(the default is a slug of the name).

## 2. Store the key

```bash
subagent-mcp config key set openai-fast      # interactive prompt, never echoed
# or, in a script:
printf '%s' "$OPENAI_API_KEY" | subagent-mcp config key set openai-fast --stdin
```

A local endpoint that ignores keys still needs a value the adapter can send;
any non-empty string works (the OpenAI SDK requires one).

## 3. Pick a model

`list_models` (MCP) or **Test & Fetch Models** (GUI Tab 2) calls `GET /v1/models`.
Cheap starting points are `gpt-4o-mini` / `gpt-4.1-mini`; use an o-series or
gpt-5+ model when you want reasoning summaries. Model availability depends on
the account, so the GUI's searchable dropdown is the source of truth.

## 4. Thinking and parameters

| Parameter | Behaviour |
| :-- | :-- |
| `include_thinking` | On a reasoning-family model (o-series, gpt-5+) the adapter uses the **Responses API** and returns reasoning summaries as `ThinkingBlock`s. Non-reasoning models return only the final text. |
| `reasoning_effort` | Forwarded for reasoning models (`low` / `medium` / `high`). |
| `temperature`, `top_p` | **Dropped** for reasoning models with the warning `temperature dropped for openai reasoning models` (spec 4.1). |
| `max_tokens` | Mapped to `max_completion_tokens` for reasoning/gpt-5+ models; stays `max_tokens` otherwise. Lossless, so no warning. |
| `top_k` | Not supported; dropped with a warning. |
| `frequency_penalty`, `presence_penalty`, `seed`, `stop` | Supported. |
| `response_format` | `json_object` is supported. `json_schema` is downgraded to `json_object` with a warning because kernel v1 carries no schema payload. |

Warnings are not errors: the call still runs, and the adjustments appear in
`metadata.warnings` and the GUI inspector.

## 5. Multimodal input

* **Images** - `path`, `base64` or `url`; sent as `image_url` (data URI or remote URL).
* **Audio** - base64 `audio/wav` or `audio/mpeg`; sent as `input_audio`.
* **PDFs** - the OpenAI adapter has no native PDF block. Install the extraction
extra and the MIME router turns the PDF into a text attachment instead:

  ```bash
  pip install -e ".[extract]"   # from the checkout; not on PyPI yet
  ```

* **Video** - not supported by this adapter (use Gemini).

`path` attachments are subject to the File-I/O policy: `file_io.allowed_read_dirs`
must cover the directory (GUI Tab 3 or `state.json`). `base64` is capped at
`max_inline_base64_bytes` (default 4 MB).

## OpenAI-compatible endpoints

```bash
subagent-mcp config profiles create "LM Studio" --provider openai_compat \
  --base-url http://127.0.0.1:1234/v1 --model local-model
```

Notes:

* Use `openai_compat` for non-OpenAI endpoints; it is the same adapter with the
  same capability preset. Reasoning-model heuristics are **name-based for both
  OpenAI-family providers**: a local model literally named `gpt-5` or `o3` has
  `temperature`/`top_p` dropped, and with `include_thinking` + no attachments
  the adapter calls the **Responses API**, which many local servers do not
  implement. Name local models without those prefixes (e.g. `qwen3-8b`) or
  leave `include_thinking` off.
* The adapter sends standard Chat Completions requests. If the endpoint only
  implements part of the API (no `GET /models`, no audio parts), `list_models`
  or an attachment call will fail with a readable provider error.
* **Azure OpenAI** needs different paths and an `api-key` header; this build has
  no first-class Azure adapter. Point `openai_compat` at a gateway that speaks the
  standard protocol, or use the public OpenAI provider.

## Troubleshooting

| Symptom | Likely cause |
| :-- | :-- |
| `MissingAPIKeyError` | No key stored for the profile (or the keyring is unavailable). Run `config key set`; on headless Linux see [troubleshooting](../troubleshooting.md#keyring-headless-linux). |
| 401 / `invalid_api_key` | Wrong key, or the key belongs to another base URL. |
| 404 model not found | The model id is not available on this account/endpoint; use `list_models`. |
| `temperature dropped ...` | Expected on reasoning models; remove the parameter to silence it. |
| Connection errors to a local server | The base URL must include `/v1` when the server expects it, and the server must be listening on an address the daemon can reach. |
