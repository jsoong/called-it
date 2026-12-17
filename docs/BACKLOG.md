# Backlog

Out-of-scope ideas and leftovers, one line each with the reason. Pick up only when a card asks or there is slack.

- Starlette 1.x warns that `TestClient` on `httpx` is deprecated (suggests `httpx2`); revisit if a release removes
  support. Warning only; tests pass. (T00)
- Friendly 404 page with the site nav, so a mistyped URL is not a bare JSON error (NFR-11 "no empty states"). (T00)
- Self-host the Tailwind build if the CDN slows first paint past 3 s (WEB-1); `site.css` already keeps pages legible
  without it. (T00)
- Parser: a European decimal comma (`"0,65"`) reads as two numbers → `ambiguous` (one re-ask). Accept it only if
  real players send it. (T02)
- Parser: numbers glued to letters on the left (`"Q2: 70"`) count as tokens → `ambiguous`. Fine while prompts never
  show such codes; revisit if SMS copy starts showing `D1`/`H1`. (T02)
- `next_local_midnight_utc` uses wall-clock midnight; the CLI climate day is local *standard* time, so in summer it
  ends at 01:00 daylight time. Irrelevant for a December event; fix before reusing settlement in DST. (T03)
- Confirm the NBS `txn` daytime window (~7 AM–7 PM LST) from the NBM text card when T01 can reach it (vlab returned
  403 to T03). (T03)
- Blind Replay v1 has no item from Dec 16 (the outcome-blind rule filled all bands by Dec 15). v2 (T19) adds Friday
  rounds anyway. (T03)
- Look at the Blind Replay on a real phone and a projector (T04 ran headless: layout checked in HTML/CSS and tests
  only); tune spacing if anything wraps badly. (T04)
- Weekday/month names in replay dates come from `strftime` (`%a`, `%b`), i.e. the process locale (C/English on
  Railway). Use fixed English names if a host ever sets another locale. (T04)
- Self-host htmx next to the Tailwind item if the CDN is slow; the replay already works without JavaScript (plain form
  posts get the full page). (T04)
