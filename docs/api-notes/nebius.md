# Nebius Token Factory (open-weight AI forecasters, MOD-1…MOD-6)

Checked live on **2026-12-19 ~19:00 UTC** (T08: model list, prices, the 402) and **2026-12-20 ~10:50 UTC** (T08 retry:
real completions from both models) with the account's key from `.env`. Fixtures: `tests/fixtures/nebius/`.
Code: `app/data/nebius.py` (HTTP), `app/core/model_prompt.py` (catalog, prompt, hash, parser, cost),
`app/services/models_llm.py` (input-hash-gated refresh), `tests/test_nebius_live.py` (`live`).

## Endpoints and auth

- Base URL `https://api.tokenfactory.nebius.com/v1/` (`NEBIUS_BASE_URL`), OpenAI-compatible.
  Header `Authorization: Bearer <NEBIUS_API_KEY>`. The key goes in this header only, never in a body, row or log line.
- `GET /v1/models` → 200 `{"object": "list", "data": [{"id", "created", "object": "model", "owned_by": "system"}]}`,
  24 models on 2026-12-19 (fixture `models.json`). **`created` is when Token Factory listed the model, not its public
  release** (e.g. Gemma 3 27B shows 2026-12-19), so release dates come from the vendors (below).
- `GET /v1/models?verbose=true` adds `name`, `description`, `context_length`, `quantization`, `pricing` (USD **per
  token** as strings: `prompt`, `completion`, `input_cache_read`), `per_request_limits` (`tokens_per_minute`,
  `requests_per_minute`), `regions` (`eu-north1`, FI), `supported_features` (`json_mode`, `structured_outputs`,
  `reasoning`, `tools`) and `supported_sampling_parameters` (fixture `models_verbose_picked.json`).
- `POST /v1/chat/completions`: OpenAI body (`model`, `messages`, `temperature`, `max_tokens`, `response_format`).
  Token Factory serves models with vLLM and "supports most of OpenAI compatible generation parameters" (docs
  overview); a `-fast` suffix on the model name picks the Fast flavor (same outputs, other price/latency). We use the
  base flavor.
- Docs index: `https://tokenfactory.nebius.com/llms.txt`; rate limits:
  `https://docs.tokenfactory.nebius.com/ai-models-inference/rate-limits`. The price page
  (`https://tokenfactory.nebius.com/organization/prices`) needs a login (403 to anonymous GETs).

## The models we picked (≥ 2 families, public before 2026-12-01)

| Display name | Model ID | Family / developer | Public release | License | Price (base, USD per 1M tokens) | Features (verbose list) |
|---|---|---|---|---|---|---|
| Qwen3 30B | `Qwen/Qwen3-30B-A3B-Instruct-2507` | Qwen3 / Alibaba Qwen team | 2025-07-30 | Apache-2.0 | 0.10 in / 0.30 out | json_mode, structured_outputs, tools |
| gpt-oss 120B | `openai/gpt-oss-120b` | gpt-oss / OpenAI | 2025-08-05 | Apache-2.0 | 0.15 in / 0.60 out | json_mode, structured_outputs, reasoning, tools |

- Release dates: Qwen's GitHub changelog lists "2025.07.30: Qwen3-30B-A3B-Instruct-2507 is released" (some US
  listings say Jul 29, the time-zone difference); OpenAI's "Introducing gpt-oss" post is dated Aug 5, 2025. Model
  cards: `https://huggingface.co/Qwen/Qwen3-30B-A3B-Instruct-2507` (non-thinking only: no `<think>` blocks),
  `https://huggingface.co/openai/gpt-oss-120b` (reasoning model, effort low/medium/high).
- Why these: two unrelated developers, both widely known open-weight releases with permissive licenses, both list
  `json_mode`, both cheap; one plain instruct model and one reasoning model, so the reveal compares two styles.
  Considered and not picked: `google/gemma-3-27b-it` (no `json_mode` in the verbose list), `NousResearch/Hermes-4-405B`
  (10× the price), and models newer than our knowledge whose release dates we couldn't check quickly.
- Request settings: `temperature: 0` and `response_format: {"type": "json_object"}` for both. Qwen gets
  `max_tokens: 64` (a reply is ~10 tokens). gpt-oss gets `reasoning_effort: "low"` and `max_tokens: 1024`, because
  its thinking tokens count against `max_tokens` before the answer appears; its thinking comes back in
  `message.reasoning` (recorded live; not `reasoning_content`) and is never read as the answer.
- Cost per call (estimate from the prompt's ~120–160 input tokens): Qwen ≈ $0.000015, gpt-oss ≈ $0.00007 (with ~70
  thinking tokens). Questions change facts roughly hourly (new NBM run), so 2 questions × 2 models × ~24 runs ≈ 100
  calls/day ≈ $0.01/day, far below `NEBIUS_DAILY_SPEND_LIMIT_USD`.

## Responses and errors we handle

- 200: `choices[0].message.content` is the answer text; `usage.prompt_tokens` / `usage.completion_tokens` are what
  Token Factory bills (we store them as `tokens_in`/`tokens_out` and price them with the table above). The answer must
  be exactly `{"probability": <number in [0, 1]>}` (one surrounding Markdown fence tolerated); anything else is
  retried once, then stored as "no forecast" (`p = NULL`).
- **402** (recorded live, fixture `error_402_credit_exhausted.json`): `{"error": {"type": "insufficient_quota",
  "message": "Payment Required: You have exhausted your budget. Please add funds to continue using the API.",
  "code": "credit_balance_exhausted"}, "detail": "…"}`. Returned in ~300 ms to every completion on 2026-12-19 while
  `GET /models` still worked. We log the call (`p = NULL`, error `HTTP 402 credit_balance_exhausted: …`), don't retry
  within the run, ask again on the next run, and the `refresh_models` job fails so alerts fire.
- **429** (docs): project rate limit; `Retry-After` header in seconds. Handled like 402 (next run asks again).
  Defaults are dynamic (example baseline 60 requests/min, 400k tokens/min; the verbose list shows 600 RPM for both
  models). We make at most 4 calls at a time.
- **529** (docs): "System is overloaded" on serverless endpoints; retried with backoff like any 5xx (2 retries).
- Rate-limit headers (docs): `x-ratelimit-limit-requests|tokens`, `x-ratelimit-remaining-*`, `x-ratelimit-reset-*`,
  `x-ratelimit-over-limit: yes` (an early warning). Not read yet.

## Verified live on 2026-12-20 (after credits were added)

`python -m pytest -m live tests/test_nebius_live.py` passed (GET `/models` lists both picks; one real call per model
through `models_llm.refresh_models`), and one more call per model recorded `chat_completion_{qwen,gpt_oss}.json`:

| Model | Answer (`content`) | Response time | Tokens in / out | Cost estimate |
|---|---|---|---|---|
| Qwen3 30B | `{"probability": 0.45}`, then `0.42` | 743 ms, 591 ms | 133 / 10 | $0.000016 |
| gpt-oss 120B | `{"probability": 0.37}`, then `0.38` | 748 ms, 506 ms | 183 / 69, 183 / 37 | $0.00005–0.00007 |

- `response_format: json_object` is accepted by both; the answer is exactly the requested object in `content`.
- `reasoning_effort: "low"` is accepted by gpt-oss; its thinking comes back in **`message.reasoning`** (not
  `reasoning_content`) and is billed inside `completion_tokens` (`completion_tokens_details` is `null`).
- The 200 body is vLLM's (`system_fingerprint: "vllm-v0.22.0-…"`), with extra null fields (`refusal`, `audio`,
  `tool_calls: []`, `prompt_logprobs`, `kv_transfer_params`) and `usage.prompt_tokens_details.cached_tokens` (64 of 183
  on a repeat prompt: Token Factory caches prompt prefixes; cached input is cheaper, so our estimate runs slightly high).
- Response times ~0.5–0.75 s for both at low effort, far inside the 45 s read timeout.

## Brief proof checks (docs/briefs/nebius.md)

- Model ID and Token Factory code in the public repo, key out of it: `app/core/model_prompt.py` (IDs),
  `app/data/nebius.py` (calls); the key only in env.
- Live model name **and actual response time** beside the result: reveal (web "Qwen3 30B (open AI, 8:20 AM EST,
  answered in 420 ms)"; text "AI: Qwen3 30B 35% in 420 ms · …"), `/proof` (median response per model, one real call
  with its response time) and the server response `/proof.json` (`median_response_ms`, `sample.response_ms`).
- "Check Token Factory recorded the tokens": compare `/proof.json` token counts with the Token Factory usage page
  (Jason: the Dec 20 live calls above should appear there; screenshot for the submission).
