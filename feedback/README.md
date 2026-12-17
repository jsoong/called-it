# feedback/ (private: gitignored, copied into agent worktrees)

The autopilot watches two files here. Agents read them; they never edit them.

## `peer-notes.md` — the 2 notes you receive on v1 (needed by T14 for v2)

One heading per note, then the note text and who/where (no phone numbers):

```
## PN-1
From: @handle in #show-your-v1, Thu 6:10 PM
"Took me a second to see what the % was a chance of."

## PN-2
From: peer review in the app
"Show which forecast run the number came from."
```

## `user-feedback.md` — outside players (needed by T21 for v4)

```
## UF-1 (consent to quote: yes)
From: friend via FEEDBACK text, Fri 2 PM
"I'd play every day if it told me my streak."
```

Only quotes marked `consent to quote: yes` may appear publicly. T14/T21 wait for these files until their soft
deadlines, then proceed with their documented fallback.
