"""The 1-tap copy/share block shown after a Blind Replay and after a live round (WEB-8).

Share text carries no personal data (no nickname, player id, cookie or number) and no call to vote. After a live
round it carries no probability at all: the questions are still open for whoever gets the link, so the baseline,
sims, AI picks and crowd stay blind (I1), and so does the sharer's own call. After a Blind Replay it may say how the
player did, because those days are settled and their numbers are public on the replay anyway.
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urljoin

from app.channels import formatting
from app.services.replay import ReplaySummary

LIVE_SHARE_PATH = "/live?ref=share"  # `?ref=` becomes the new player's source tag (USR-3)
REPLAY_SHARE_PATH = "/"


@dataclass(frozen=True)
class ShareBlock:
    """What the block shows: a title, the text that gets copied or shared, and the link inside it."""

    title: str
    text: str
    url: str


def share_url(base_url: str, path: str) -> str:
    """`path` on the public site: `https://called-it.example` + `/live?ref=share`."""
    return urljoin(base_url.rstrip("/") + "/", path.lstrip("/"))


def replay_share(summary: ReplaySummary, base_url: str) -> ShareBlock:
    """After the Blind Replay: how many settled days beat the baseline and the mean edge, plus the link."""
    url = share_url(base_url, REPLAY_SHARE_PATH)
    days = "day" if summary.total == 1 else "days"
    text = (f"I beat the weather-model baseline on {summary.beat_count} of {summary.total} settled {days} "
            f"in the Called It Blind Replay (mean edge {formatting.signed(summary.mean_edge)}). "
            f"Can you call it better? {url}")
    return ShareBlock(title="Share your replay", text=text, url=url)


def live_share(base_url: str) -> ShareBlock:
    """After a live round: an invitation with no numbers (the questions are still open for the reader)."""
    url = share_url(base_url, LIVE_SHARE_PATH)
    text = ("I just made my calls on today's real temperatures in Called It, against weather models and "
            "open-weight AI. The official NWS reading settles it. Make yours before it locks: " + url)
    return ShareBlock(title="Invite a friend", text=text, url=url)
