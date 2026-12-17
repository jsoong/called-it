# Test fixtures

Recorded API payloads live in `tests/fixtures/<source>/` (added by the spike tasks T01, T03, T08, T11).
Keep each file trimmed (< 300 KB), with no secrets and nothing phone-shaped: `scripts/check_invariants.py` scans
this folder.
