"""Public changelog (PROG-1): `data/changelog.yaml` → typed entries, newest first.

Milestone cards (T04, T14, T19, T21, T23) append entries; see SPEC §11 for the format.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml

CHANGELOG_PATH = Path(__file__).resolve().parent.parent / "data" / "changelog.yaml"
REPO_URL_PLACEHOLDER = "<GITHUB_REPO_URL>"


@dataclass(frozen=True)
class Change:
    what: str
    source: str
    evidence: str | None = None


@dataclass(frozen=True)
class ChangelogEntry:
    version: str
    date: str  # "2026-12-18 10:40 ET"
    title: str
    tag_url: str | None
    changes: tuple[Change, ...]


def _resolve_tag_url(raw: object, repo_url: str | None) -> str | None:
    if not raw:
        return None
    url = str(raw)
    if REPO_URL_PLACEHOLDER in url:
        if not repo_url:
            return None
        url = url.replace(REPO_URL_PLACEHOLDER, repo_url.rstrip("/"))
    return url


def parse_changelog(text: str, repo_url: str | None = None) -> list[ChangelogEntry]:
    """Parse changelog YAML into entries sorted newest first (by `date`, then later-in-file first).

    Raises `ValueError` when the YAML isn't a list of entries with `version`, `date` and `title`.
    """
    data = yaml.safe_load(text) or []
    if not isinstance(data, list):
        raise ValueError("changelog must be a YAML list")
    entries: list[tuple[str, int, ChangelogEntry]] = []
    for index, item in enumerate(data):
        if not isinstance(item, dict) or not all(item.get(k) for k in ("version", "date", "title")):
            raise ValueError(f"changelog entry {index} needs version, date and title")
        changes = tuple(
            Change(what=str(c["what"]), source=str(c.get("source", "")), evidence=c.get("evidence"))
            for c in item.get("changes") or []
            if isinstance(c, dict) and c.get("what")
        )
        entry = ChangelogEntry(
            version=str(item["version"]),
            date=str(item["date"]),
            title=str(item["title"]),
            tag_url=_resolve_tag_url(item.get("tag_url"), repo_url),
            changes=changes,
        )
        entries.append((entry.date, index, entry))
    entries.sort(key=lambda t: (t[0], t[1]), reverse=True)
    return [e for _, _, e in entries]


def load_changelog(path: Path = CHANGELOG_PATH, repo_url: str | None = None) -> list[ChangelogEntry]:
    """Read and parse the changelog file; a missing file is an empty changelog."""
    if not path.exists():
        return []
    return parse_changelog(path.read_text(encoding="utf-8"), repo_url)
