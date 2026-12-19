"""The Linq text channel (SPEC §6.2; LINQ-1…LINQ-10): iMessage/RCS/SMS through Linq's Partner API V3.

- `client.py`: the async HTTP client (sends with the idempotency key in the body, typing, tapbacks, chat lookup,
  webhook subscriptions), 403/429/5xx handling and the per-chat send limit.
- `webhooks.py`: `POST /webhooks/linq` (Standard Webhooks signature, dedupe, sanitized storage, 200 at once) and
  `ensure_webhook` for `POST /admin/linq/ensure-webhook`.
- `bot.py`: what each inbound text does (keywords, onboarding, cap, group guard, lock → typing → tapback → reveal →
  next), the 1-minute sweep, and the settlement-text notifier.
- `messages.py`: every word the bot sends, and the limits each message must meet (plain text, ≤ 6 lines, links alone).

Channels only render: game numbers come from `app/services/play.py` and `app/services/leaderboard.py`.
"""
