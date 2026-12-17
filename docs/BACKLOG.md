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
