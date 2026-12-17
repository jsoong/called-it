# Test fixtures

Recorded API payloads live in `tests/fixtures/<source>/` (added by the spike tasks T01, T03, T08, T11).
Keep each file trimmed (< 300 KB), with no secrets and nothing phone-shaped: `scripts/check_invariants.py` scans
this folder.

- `iem/` (T03, fetched 2026-12-17): CLI JSON for KNYC/KMDW (Dec 10–16 rows), six Dec 14–16 CLI bulletins
  (header + temperature block) and NBS MOS runs 00/06/12Z for Dec 14–16 (both stations per file). Refresh with
  `python scripts/build_replay_v1.py --fetch`. Field notes: `docs/api-notes/iem.md`.
