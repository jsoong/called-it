# Linq Partner API V3 (iMessage / RCS / SMS)

Verified on **2026-12-19 15:40–16:10 UTC** (T11). Sources: the docs index `https://docs.linqapp.com/channel/imessage/llms.txt`,
the per-page `.md` links listed below and the OpenAPI file `https://cdn.linqapp.com/openapi/linq-api-v3.yaml`
(cached under `.cache/linq/` for reading, not committed). Live: **read-only GETs only**, with `LINQ_API_KEY`, by
`python scripts/spike_linq.py` (13 checks: 12 PASS, 1 FAIL, which is the config finding below). Nothing was sent, no
typing/reaction/contact-card call was made, no webhook subscription was created or changed. Fixtures:
`tests/fixtures/linq/` (doc examples, phone numbers replaced by placeholders). Decisions: D-030.

> **Action for Jason: `LINQ_PHONE_NUMBER` is not the Linq line.** The value in `.env` doesn't match the one line
> `GET /v3/phone_numbers` returns. It matches a participant of one of the line's chats, i.e. the phone that texted
> the line (most likely yours). The web "Play by text" panel, the `sms:` link and the QR code (WEB-4, LINQ-9) all show
> this value, so on a deploy with the same setting the site would show that personal number and send players to it.
> Fix: copy the number shown for the line in the Linq dashboard into `LINQ_PHONE_NUMBER` in `.env` **and** on Railway,
> then re-run `python scripts/spike_linq.py`: the `phone_number_is_the_line` check turns PASS.

## Base URL and auth

- Server `https://api.linqapp.com/api/partner`, every path starts with `/v3/`. `LINQ_API_BASE` is
  `https://api.linqapp.com/api/partner/v3`, so the client calls relative paths (`/chats/{chatId}/messages`).
- `Authorization: Bearer <LINQ_API_KEY>` on every request. Live: no header → **401**, error code `2004`
  ("Authorization header required"); with the key → 200. Every response carries an `X-Trace-ID` header (live), and
  error bodies a top-level `trace_id`. Log the trace id, never the key.
- The token decides which lines you can send from, which data you can read, and your limits.

## Sending a message (every reply and settlement text)

`POST /v3/chats/{chatId}/messages` (operation `sendMessageToChat`) → **202 Accepted** with
`{"chat_id": …, "message": {"id", "parts", "created_at", "sent_at": null, "delivered_at": null,
"delivery_status": "pending", "effect", "from_handle", "service", …}}`. Store `message.id` as
`message_log.linq_message_id`. `delivery_status` ∈ `pending, queued, sent, delivered, received, read, failed`.
Fixtures: `send_message_request.json`, `send_message_response_202.json`.

```json
{"message": {"parts": [{"type": "text", "value": "Locked: you 65%\n…"}],
             "idempotency_key": "in-89e3566e-1d13-49e5-a8ee-48490d5bfeb7-2"}}
```

- **Endpoint choice (D-030):** we always reply inside the chat the player opened, so `chatId` comes from the webhook
  (`data.chat.id`). Not used: `POST /v3/chats` (creates a chat with an explicit `from`; rejects links and URLs in the
  first message) and `POST /v3/messages` (takes `to` and picks the line itself; Linq's default for line pools,
  pointless with one sandbox line and inbound-first chats).
- **Parts:** `text` (`value` ≤ 10,000 chars), `media` (`url` or `attachment_id`), `link` (`value` URL ≤ 2,048 chars,
  rich preview on iMessage/RCS), `app_clip`, `imessage_app`. 1–100 parts. **Two text parts in a row are rejected**.
  `link`, `app_clip` and `imessage_app` must be the **only** part of their message. So the `WEB` reply is its own
  message with a single `link` part (`send_message_link_request.json`), as SPEC §6.2 already says.
- Plain text only for us: no `text_decorations`, `subject` or markdown (LINQ-5). Text is sent as written; `\n` makes
  lines.
- Top-level options: `override_optout` (see opt-out below), `force_notify` (iMessage "Notify Anyway"; we don't use
  it).
- Threaded replies exist (`message.reply_to.message_id`); we don't need them.

### Idempotency (I16)

- The key goes **inside the message object**: `message.idempotency_key`, max **255** chars. Confirmed for
  `POST /v3/chats/{chatId}/messages` (body only). `POST /v3/messages` and `POST /v3/chats` also accept an
  `Idempotency-Key` header, but the body field works on all three, so we only use the body.
- Charset: Linq only limits the length (the docs' examples use `unique-request-id-123`, `msg-abc123xyz`,
  `poll-abc123`). Our stricter rule `/^[a-zA-Z0-9_-]+$/` (no colons) stays, and the keys
  `in-{inbound_message_id}-{n}`, `settle-{question}-{player}`, `settle-{question}-{player}-r{n}`, `card-{player}` all
  fit (a message id is a UUID, so `in-<36 chars>-<n>` is about 41 chars).
- **Repeated key:** if the message with that key was processed, Linq returns the **original response** and sends
  nothing. If that message **failed**, the same key sends it again. If it was deleted (or was ephemeral and expired),
  the same key returns **404** and nothing is resent. Over SMS/RCS a multi-part message with media goes out part by
  part; a retry with the same key sends only the missing parts (we send one text part, so this doesn't apply).
- Reactions, typing and contact-card shares have **no idempotency key**. A retried tapback may double up; retry them
  at most once and only on 5xx/timeouts.
- Live: the newest chat had 3 messages (2 text, 1 link), none with an idempotency key (sent before this app existed).
  `GET /v3/chats/{id}/messages` returns the older flat message shape (`chat_id`, `from`, `from_handle`, `is_from_me`,
  `parts`, `delivery_status`, `service`, …), not the webhook shape.

## Typing indicator (LINQ-6 floor)

- Start: `POST /v3/chats/{chatId}/typing` → **204**, no body. Stop: `DELETE /v3/chats/{chatId}/typing` → 204.
- Shows ~85–90 s; sending a message clears it (so T12 needn't call stop before the reveal). Refresh every 60 s for
  longer work.
- **iMessage only.** On RCS/SMS chats the request is still accepted (204) and nothing shows. Works in direct and
  group chats (the SPEC's "1:1 only" is our rule, not Linq's).
- Best effort: a 204 means accepted. If we haven't sent anything in the chat in the last ~5 minutes, it may not reach
  the recipient. At lock time our last message (the question) can be older than that, so the indicator may not show.
  Fine: it's craft, not logic.

## Reactions / tapbacks (LINQ-6 floor)

- `POST /v3/messages/{messageId}/reactions` with `{"operation": "add", "type": "like"}` → **202**
  `{"status": "accepted", "trace_id": …, "message": "Reaction processed"}`. `messageId` is the player's inbound
  message, `data.id` in the webhook. Fixtures: `reaction_request.json`, `reaction_response_202.json`.
- Built-in tapbacks (`type`): `love`, `like`, `dislike`, `laugh`, `emphasize`, `question`. Also `custom` (+
  `custom_emoji`, or an uploaded image: iMessage only, else `2029`) and `sticker` (iMessage only). Optional
  `part_index`. `operation: "remove"` takes the tapback back.
- **Per service:** iMessage shows the tapback. RCS sends it as the emoji (👍). **SMS sends it as a separate text**
  like `Liked "65"`. So on SMS a tapback is a 4th visible message, mostly noise → D-030: tapback only when the
  inbound `data.service` is `iMessage` or `RCS`.

## Effects (LINQ-6 tier 1, T17)

- `message.effect = {"type": "screen" | "bubble", "name": …}` on a send. Screen: `confetti`, `fireworks`, `lasers`,
  `sparkles`, `celebration`, `hearts`, `love`, `balloons`, `happy_birthday`, `echo`, `spotlight`. Bubble: `slam`,
  `loud`, `gentle`, `invisible`. One effect per message. The confetti name is **`confetti`** with `type: "screen"`
  (`send_message_confetti_request.json`).
- iMessage only; silently ignored on RCS and SMS (the text still goes out). Not allowed on `POST /v3/chats` (first
  message), irrelevant to us.

## Contact card (LINQ-6 tier 1, T17)

- Share: `POST /v3/chats/{chatId}/share_contact_card`, no body → **204**. Shares the card set up for the chat's line
  (iMessage "Name and Photo Sharing", not a vCard). Needs an active card for the line (else **404 / `2012`**), an
  iMessage chat (no effect on RCS/SMS) and **at least one earlier outbound message** in the chat. Rate limit: **1 per
  chat per 5 minutes** (429); calling twice in 24 h doesn't prompt twice. Linq suggests re-sharing about once a day.
- Card setup: `GET /v3/contact_card[?phone_number=+1…]` → `{"contact_cards": [{phone_number, first_name, last_name,
  image_url, is_active}]}`. `POST /v3/contact_card` creates (409 / `2014` if one exists), `PATCH
  /v3/contact_card?phone_number=…` updates. Also possible in the dashboard.
- **Live:** one card exists for our line, `is_active: false`, `first_name` empty, no image. T17 must `PATCH` it (not
  `POST`) with a name and image, then confirm `is_active: true` before sharing. (A read-only spike can't fix it.)

## Webhook subscriptions (T12 `POST /admin/linq/ensure-webhook`)

- List: `GET /v3/webhook-subscriptions` → `{"subscriptions": [{id, target_url, subscribed_events, phone_numbers,
  routing_key_header, routing_id_header, is_active, created_at, updated_at}]}`. **No `signing_secret` in the list**
  (confirmed live).
- Create: `POST /v3/webhook-subscriptions` with `{"target_url": "https://…/webhooks/linq?version=2026-02-03",
  "subscribed_events": [...]}` (optional `phone_numbers` filter) → **201** with the same fields plus
  **`signing_secret`** (`whsec_…`), **returned only here; it can't be retrieved later**. Persist it to `app_kv`
  before doing anything else (D-030). `target_url` must be HTTPS. Fixtures: `webhook_subscription_created_201.json`,
  `webhook_subscriptions_list.json`.
- **Each `target_url` can be used once per account.** So ensure-webhook: list → if one has exactly our target URL,
  reuse it (secret from `LINQ_WEBHOOK_SECRET` or `app_kv`, else `{"warning": "missing_secret"}`) → else create. To
  rotate a secret: delete + recreate (`PATCH /v3/webhook-subscriptions/{id}` can't change it).
- Payload version: `?version=2026-02-03` on the target URL is **confirmed**; without it a subscription gets the latest
  version at creation time. Our route reads and ignores the query parameter.
- **Events to subscribe:** `message.received` (the game), `message.failed` (mark `message_log` failed, error code in
  `data.code`), `message.delivered` (delivery latency on `/proof`; iMessage only: SMS never sends delivered/read). Live
  `GET /v3/webhook-events` lists 74 types including these three.
- **Live:** the account already has one subscription, **owned by Linq**: target on `webhook.linqapp.com`, events
  `["chat.created"]`, filtered to our line, no version, created 2026-12-19 (with the sandbox). Ensure-webhook must
  never modify or delete subscriptions whose URL isn't ours.
- Delivery: response timeout **10 s**; retried on 5xx, 429, timeouts and connection errors (not on other 4xx) with
  exponential backoff (1 s, 2 s, 4 s … capped at 10 min, with jitter) for **1 hour** after the event; at-least-once,
  so duplicates happen. 3xx redirects aren't followed as POSTs (301/302/303 become GET), so register the final URL
  (no trailing-slash or `www` redirects). All deliveries come from `54.157.59.12` (still verify signatures).

## Signature (Standard Webhooks)

- Headers: `webhook-id` (event identifier), `webhook-timestamp` (Unix seconds), `webhook-signature`
  (space-separated list of `v1,<base64>`). Deprecated `X-Webhook-Event`, `X-Webhook-Subscription-ID`,
  `X-Webhook-Timestamp`, `X-Webhook-Signature` (hex) are also sent; we ignore them.
- Signed content: `"{webhook-id}.{webhook-timestamp}.{raw body}"`, the **raw** bytes (never re-serialized JSON).
  Key: the secret minus `whsec_`, base64-decoded. HMAC-SHA256, base64, compare in constant time against each `v1,`
  entry; any match passes.
- **Tolerance:** Linq says reject timestamps more than **5 minutes old**. Standard Webhooks also rejects ones more than
  5 minutes in the future; we do both (D-030).
- A retry carries a fresh `webhook-timestamp` and `webhook-signature`; the body (`event_id`, `created_at`, `data`) stays
  identical. `scripts/spike_linq.py: standard_webhook_signature` reproduces Standard Webhooks' published test vector
  (`tests/test_linq_fixtures.py`); `tests/linq_fakes.py: signed_headers` signs fixture bodies for T12's tests.

## Inbound payload: `message.received`, version 2026-02-03

Envelope (every event): `api_version` (`v3`), `webhook_version`, `event_type`, `event_id` (UUID, **the dedupe key**,
same on every retry), `created_at`, `trace_id`, `partner_id`, `data`. Fixtures: `webhook_message_received.json`
(iMessage 1:1, docs), `…_sms.json` and `…_group.json` (derived), `…_v2025.json` (old version, docs).

| Field | Meaning / our use |
|---|---|
| `data.chat.id` | Linq chat id (UUID) → `players.linq_chat_id`; every send goes to `/v3/chats/{id}/…` |
| `data.chat.is_group` | `true` → GROUP copy once, then silence (LINQ-10). **Nullable** in the schema: if `null`, read `is_group` from `GET /v3/chats/{id}` (always present there); if that fails, mark the event `error` for the sweep, don't guess (D-030) |
| `data.chat.health_status.status` | `HEALTHY`, `AT_RISK`, `CRITICAL`, `OPTED_OUT` (+ `doc_url`, `updated_at`) → `players.chat_health` |
| `data.chat.owner_handle` | our line (`is_me: true`, may carry `line_type`); nullable |
| `data.id` | the inbound **message id**: tapback target, `in-{id}-{n}` key seed, second dedupe key |
| `data.direction` | `inbound` here (`message.sent` echoes ours as `outbound`); process only `inbound`, never answer ourselves |
| `data.sender_handle.handle` | the player's phone (E.164) or an Apple ID **email**. Hash it with `PHONE_HASH_SALT` at once; never store or log it raw |
| `data.sender_handle.service`, `data.service` | `iMessage`, `RCS` or `SMS`: the transport of this message. Decides tapback (D-030) and what renders |
| `data.parts[]` | `{"type": "text", "value": "65"}` (also `media`, `link`, …). Join the text parts and parse that; no text → ASK_NUMBER path |
| `data.sent_at` | when the player sent it. `lock_ts` stays `webhook_events.received_at` (SPEC §5.6) |
| `data.device_id`, `device_status`, `device_first_seen_at` | iMessage only; ignore |
| `data.zero_retention` | `true` on zero-day-retention lines: `parts` is then **empty**. Not our case (sandbox) |
| `data.effect`, `reply_to`, `subject`, `delivered_at`, `read_at`, `reconciled_at` | ignore |

The 2025-01-01 version (subscriptions created before Feb 3, 2026 or with `?version=2025-01-01`) nests things
differently: `data.chat_id`, `data.is_group`, `data.from`, `data.message.{id, parts}`. Our subscription pins
2026-02-03, so T12 refuses another `webhook_version` (log, 200, no reply) rather than guessing.

Other events: `message.failed` → flat `data.{chat_id, message_id, code, detail_code, reason, service, failed_at}`
(same in both versions; branch on `code`, never on `detail_code`; `webhook_message_failed.json`).
`message.delivered` → same shape as `message.received` with `direction: "outbound"` and `delivered_at` set.

## Chat health and opt-out (I9, G10)

- `health_status.status` is on every chat read and every chat-related webhook: `HEALTHY` (send), `AT_RISK` (Needs
  Attention: 3+ of our messages in 7 days with < 3 replies; slow down), `CRITICAL` (pause), `OPTED_OUT`.
- **Linq enforces opt-out itself.** If the whole trimmed message is exactly `STOP`, `UNSUBSCRIBE`, `OPTOUT`,
  `CANCEL`, `END` or `QUIT` (case-sensitive; `OPT OUT` in any casing/spacing/hyphenation), every send to that person,
  in every chat on every line, is rejected with **403 / `2024`** before queueing. That includes our STOP confirmation:
  **the one confirmation must carry top-level `override_optout: true`** (`send_message_stop_confirmation_request.json`).
  The flag applies to that request only, each use is recorded against the key, so never use it on any other message or
  in a retry loop.
- Linq clears the block as soon as the person sends **any** non-keyword message. Our rule (STOP is permanent until
  `PLAY`/`START`) is stricter and stays ours: a stopped player who texts "hi" is unblocked at Linq but we stay silent.
- Our keywords are case-insensitive first words (SPEC §6.2), Linq's are exact whole messages. So lowercase `stop`
  isn't blocked by Linq and our confirmation would go through without the flag; sending it with the flag is harmless.
  A `2024` on any other send means "stopped": mark the player stopped, don't retry.
- `OPTED_OUT` marks only the chat where the keyword arrived; Linq says gate on the 403, not the status.

## Errors (envelope and what T12 does)

Every error: `{"success": false, "error": {"status", "code", "message", "doc_url"[, "retry_after"]}, "trace_id"}`
(live 401 matched). Ranges: 1xxx request (don't retry), 2xxx resource (don't retry), 3xxx server (retry with
backoff), 4xxx delivery (sometimes), 5xxx files.

| HTTP / code | Meaning | T12 |
|---|---|---|
| 401 / 2004 | bad or missing bearer | alert; nothing to retry |
| 403 / 2024 | recipient opted out (Linq STOP block) | mark player stopped; never retry |
| 403 / 2008 | sandbox: recipient must text first | can't happen inbound-first (I10); log |
| 403 / 2005, 2026, 2027 | access denied / handle blocked / line restricted by reputation | mark chat unhealthy, stop (SPEC: 403 → unhealthy) |
| 409 / 2013 | chat unavailable (left/deleted) | mark chat unhealthy |
| 409 / 2009 | chat still being created | retry once after a few seconds |
| 429 / 1007 | rate limited | wait `Retry-After` header (= `error.retry_after`, seconds); bounded retries |
| 5xx / 3xxx, 503 / 4004 | transient | retry with the **same** idempotency key |

Fixtures: `error_401.json`, `error_403_opted_out.json`, `error_403_sandbox_recipient.json`,
`error_409_chat_unavailable.json`, `error_429.json`.

## Rate limits

- **30 messages per 60 s per sender–recipient pair** → 429 / `1007` with `Retry-After`. Our ≤ 3 messages per
  inbound and < 30/60 s per chat (LINQ-5) stay well under it; hitting it means a loop.
- Recommended ≤ 7,000 inbound + outbound messages per line per day (not enforced). Don't open ~50+ new conversations
  per line per day (inbound-first means we never open any).
- Capability checks: 1 per 10 s (we don't use them). The debugging page also mentions a "sandbox daily cap" as a
  possible 429 cause, without a number.

## Sandbox limits

- From the challenge (REQUIREMENTS LINQ-1), not in Linq's docs: **100 contacts, 7 days**, unlimited messages. Our cap:
  70 public players + 25 reserved (LINQ-8).
- From the docs: in sandbox mode a recipient must message the line first (403 / `2008`), which our inbound-first flow
  satisfies.
- `LINQ_SANDBOX_EXPIRES_AT` = 2026-12-26 15:00 UTC (≥ Dec 23 23:59 UTC, PASS; read like `/status` reads it). The
  sandbox was provisioned 2026-12-19 (the Linq-owned subscription's creation date).

## Live account state (2026-12-19 ~16:00 UTC)

| Check | Result |
|---|---|
| Auth | 401 / 2004 without bearer; 200 with it |
| Lines (`GET /v3/phone_numbers`) | 1 line: `line_type` iMessage, `line_status` ACTIVE, `reputation.state` HEALTHY. Item keys: `id, phone_number, forwarding_number, line_type, line_status, reputation` |
| `LINQ_PHONE_NUMBER` | **not the line**; equals a chat participant (see the action at the top) |
| Subscriptions | 1, Linq-owned (`chat.created`); none of ours yet; no `signing_secret` in the list |
| Chats (`GET /v3/chats`) | 2 direct chats, 0 groups, both HEALTHY; services RCS and SMS (no iMessage chat yet). Keys: `id, display_name, group_chat_icon, handles, health_status, is_archived, is_group, service, created_at, updated_at`. **`display_name` defaults to the recipients' phone numbers**: never store or show it |
| Contact card | 1 for our line, inactive, no name or image |

Because the existing test chats ride RCS/SMS, typing, confetti and the contact card won't show in them; test those
from an iPhone (blue bubbles).

## Proof checks from `docs/briefs/linq.md` (Linq challenge brief)

The brief marks these "MUST satisfy in T11/T12". They are routes and page features, so they belong to T12 (or T18),
not this spike; they are in `docs/BACKLOG.md` so they aren't lost:

1. Share the working number and a public page with a **START** button, five redacted messages, and a way to try it
   online.
2. Public page and **`GET /api/health`** open without sign-in (alias of `/healthz`).
3. **`GET /api/turns`**, open, returns redacted recent turns/messages with all personal details stripped (phone
   numbers, raw chat ids, open-question hidden probabilities); show **5 redacted messages** on the public page.
4. **`POST /api/brain`**, wired to a public browser tester (try it online). It must go through `services/play.py` so
   the blind rule holds (I1).
5. A visible **`START` button** on the public page: `sms:<LINQ_PHONE_NUMBER>&body=START`; accept both `START` and
   `PLAY` (SPEC already does).
6. Count and show **unique Linq senders** and **total web page visits** (a persisted counter).
7. Video optional.

## Fixtures (`tests/fixtures/linq/`)

Copied from the docs on 2026-12-19, each with a `_fixture` block (source URL, date, what changed). Phone numbers are
`<PHONE_SENDER>` / `<PHONE_LINE>`; `tests/linq_fakes.py: load_linq()` fills them at load time with fictional
202-555-01nn numbers. `scripts/spike_linq.py` validators run on all of them offline (`tests/test_linq_fixtures.py`).

| File | What |
|---|---|
| `webhook_message_received.json` | docs example, 2026-02-03, iMessage 1:1, text `Hello!` |
| `webhook_message_received_sms.json` | derived: `service: SMS`, no device fields, text `PLAY` |
| `webhook_message_received_group.json` | derived: `chat.is_group: true`, text `65` |
| `webhook_message_received_v2025.json` | docs example of the old 2025-01-01 shape (to refuse) |
| `webhook_message_failed.json` | docs example, `code` 4006 |
| `send_message_request.json` | our REVEAL send with `message.idempotency_key` |
| `send_message_confetti_request.json` | settlement text + `effect: {screen, confetti}` |
| `send_message_link_request.json` | `WEB` reply: one `link` part alone |
| `send_message_stop_confirmation_request.json` | STOP confirmation with `override_optout: true` |
| `send_message_response_202.json` | docs response, trimmed |
| `reaction_request.json`, `reaction_response_202.json` | `like` tapback and its 202 |
| `error_*.json` | 401/2004, 403/2024, 403/2008, 409/2013, 429/1007 (+ `retry_after`) |
| `webhook_subscription_created_201.json` | create response with the docs' short dummy `signing_secret` |
| `webhook_subscriptions_list.json` | a Linq-owned subscription (like the live one) + ours |
| `chat_retrieve.json` | `GET /v3/chats/{id}` shape (live keys), for the `is_group: null` lookup |

Re-run: `python scripts/spike_linq.py` (network, GET only) or `--offline` (settings, sandbox expiry, fixtures).

Doc pages read: getting-started/{authentication, key-concepts, best-practices, quickstart}; guides/messaging/{index,
sending-messages, reactions, message-effects, rich-link-previews, protocol-selection}; guides/chats/{index,
typing-indicators, share-contact-card, chat-health, group-chats}; guides/contact-cards; guides/webhooks/{index,
events, subscriptions}; guides/platform/{rate-limits, debugging}; guides/resources/{faq, migration-v2-to-v3}; error;
api/resources/… for messages (create, add_reaction), chats (list, retrieve, share_contact_card, messages send,
typing start/stop), webhook_subscriptions (create, list), webhook_events (list), phone_numbers (list),
contact_card (retrieve).

## How the app uses it (T12, D-031)

- `app/channels/linq/client.py` sends only `POST /v3/chats/{chatId}/messages` with `message.idempotency_key`
  (`in-{inbound message id}-{n}`, `settle-{question}-{player}`); retries resend the identical body (5xx/timeouts with
  1 s/2 s backoff, 429 after `Retry-After` up to 60 s, 409/2009 once after 3 s); 403/2024 → player stopped, other
  403 and 409/2013 → chat marked `BLOCKED`. Typing (`POST /chats/{id}/typing`) and the `like` tapback
  (`POST /messages/{id}/reactions`, iMessage/RCS only) are retried once on 5xx only. At most 29 sends per chat per
  rolling minute, locally.
- `POST /webhooks/linq` verifies the Standard Webhooks signature over the raw body (env and `app_kv` secrets, ±5 min),
  dedupes on the body's `event_id` and on (`event_type`, message id), stores the payload with handles hashed, answers
  200, then processes in the background; `process_webhooks` sweeps leftovers every minute.
- `POST /admin/linq/ensure-webhook` lists subscriptions, reuses the exact target URL or creates one for
  `message.received`, `message.failed`, `message.delivered`, storing the creation-only secret in `app_kv`
  (`linq_webhook`) before answering; it also compares `LINQ_PHONE_NUMBER` with `GET /v3/phone_numbers`
  (`phone_numbers[].phone_number`) and hides the public text panel on a mismatch.
- Not used yet: effects (confetti) and the contact card (T17), threaded replies, `message.delivered` latencies (T18
  may read them), `GET /v3/chats/{id}` except when `chat.is_group` is null.
