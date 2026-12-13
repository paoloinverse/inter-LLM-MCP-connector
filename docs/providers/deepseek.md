# DeepSeek

Provider value: `deepseek`. The adapter is the OpenAI Chat Completions adapter
with DeepSeek's reasoning rules, pointed at `https://api.deepseek.com`.

| | |
| :-- | :-- |
| Default base URL | `https://api.deepseek.com` |
| Typical models | `deepseek-chat`, `deepseek-reasoner` |
| Thinking | `message.reasoning_content`, with a `<think>...</think>` parser fallback |
| Multimodal | text only (images/audio/video/PDF are rejected) |
| Structured output | not advertised by this adapter |

## 1. Create the profile and store the key

```bash
subagent-mcp config profiles create "DeepSeek R1" --provider deepseek \
  --model deepseek-reasoner
printf '%s' "$DEEPSEEK_API_KEY" | subagent-mcp config key set deepseek-r1 --stdin
```

Keys come from platform.deepseek.com. The profile JSON stores only a
`keyring_ref`, never the key.

## 2. Thinking traces

`deepseek-reasoner` returns its chain of thought in `reasoning_content`. Set
`include_thinking: true` on the call (or the profile's
`response_policy.include_thinking_default`) to receive it as a `ThinkingBlock`.
If the endpoint returns the trace inline in the text as `<think>...</think>`,
the adapter extracts it with the same flag. Without `include_thinking` only the
final answer is returned.

## 3. Parameter rules

| Parameter | Behaviour |
| :-- | :-- |
| `temperature`, `top_p` | **Dropped** for `deepseek-reasoner` (`temperature dropped for deepseek-reasoner`); kept for `deepseek-chat`. |
| `frequency_penalty`, `presence_penalty` | Not supported by this adapter; dropped with warnings. |
| `top_k`, `reasoning_effort`, `thinking_budget` | Not supported; dropped with warnings. |
| `max_tokens` | Stays `max_tokens` (DeepSeek's API name). |
| `seed`, `stop` | Supported. |
| `response_format` | Not supported by this adapter; dropped with a warning. |

## 4. Attachments

DeepSeek is configured as a **text-only** provider (spec 4.1: vision exists only
on compatible custom endpoints). Text/code/JSON attachments are spliced into the
prompt as text blocks; an image, audio, video or PDF attachment is rejected with
an `UnsupportedAttachmentError`. If you have a vision-capable DeepSeek-compatible
endpoint, create an `openai_compat` profile against it instead - that adapter
preset allows images.

## 5. Troubleshooting

| Symptom | Likely cause |
| :-- | :-- |
| `temperature dropped for deepseek-reasoner` | Expected: R1 ignores sampling parameters. |
| Empty `Thinking` tab | `include_thinking` is false, or the model is `deepseek-chat` (no reasoning trace). |
| 402 / insufficient balance | Top up the DeepSeek account. |
| 429 | Rate limit; lower `connection.max_concurrency` or retry. |
